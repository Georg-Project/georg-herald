import pytest

from herald.ingestion.csv_import import (
    GenericCsvProvider,
    PhoneFilterMode,
    RealmCsvProvider,
    detect_realm_headers,
)
from herald.ingestion.normalize import normalize_phone, redact_snippet
from herald.ingestion.pasted import PastedTextProvider, extract_from_text
from herald.ingestion.realm_api import (
    RealmApiConfig,
    RealmApiProvider,
    RealmApiUnavailableError,
)
from herald.security.crypto import SecretBox

PHONE_A = "(202) 555-0141"
PHONE_B = "202-555-0147"
PHONE_C = "+1 202 555 0155"


class TestNormalizePhone:
    def test_valid_us_formats(self) -> None:
        assert normalize_phone("(202) 555-0141") == "+12025550141"
        assert normalize_phone("202-555-0141") == "+12025550141"
        assert normalize_phone("2025550141") == "+12025550141"
        assert normalize_phone("+12025550141") == "+12025550141"
        assert normalize_phone("1-202-555-0141") == "+12025550141"

    def test_invalid_returns_none(self) -> None:
        assert normalize_phone("") is None
        assert normalize_phone("abc") is None
        assert normalize_phone("123") is None
        assert normalize_phone("0000000000000") is None

    def test_redact_snippet_never_contains_digits(self) -> None:
        snippet = redact_snippet("(202) 555-0141")
        assert not any(c.isdigit() for c in snippet)
        assert len(snippet) <= 12


class TestPastedText:
    def test_extracts_multiple_formats(self) -> None:
        text = (
            "John Smith (202) 555-0141\n"
            "Mary Jones, 202-555-0147\n"
            "call +1 202 555 0155 for info\n"
        )
        results = extract_from_text(text)
        numbers = {r.phone_raw for r in results}
        assert numbers == {"+12025550141", "+12025550147", "+12025550155"}

    def test_deduplicates(self) -> None:
        text = "202-555-0141\n(202) 555-0141\n+12025550141"
        results = extract_from_text(text)
        assert len(results) == 1

    def test_ignores_invalid_strings(self) -> None:
        text = "no phones here, just some text 12345 ok"
        assert extract_from_text(text) == []

    def test_name_heuristic_same_line(self) -> None:
        text = "John Smith (202) 555-0141"
        results = extract_from_text(text)
        assert len(results) == 1
        assert results[0].display_name is not None
        assert "John" in results[0].display_name

    def test_tabular_paste(self) -> None:
        text = "Name\tPhone\nSmith, John\t202-555-0141\nJones, Mary\t202-555-0147"
        results = extract_from_text(text)
        assert len(results) == 2

    def test_provider_interface(self) -> None:
        provider = PastedTextProvider(PHONE_A)
        assert provider.is_configured()
        assert provider.name == "pasted_text"

    @pytest.mark.asyncio
    async def test_provider_fetch(self) -> None:
        provider = PastedTextProvider(f"John Smith {PHONE_A}")
        recipients = await provider.fetch_recipients()
        assert len(recipients) == 1
        assert recipients[0].source == "pasted_text"


REALM_CSV = (
    "First Name,Last Name,Preferred Name,Mobile Phone,Home Phone,Work Phone,Primary Phone\n"
    "John,Smith,,202-555-0141,202-555-0147,,202-555-0141\n"
    "Mary,Jones,MJ,202-555-0155,,,\n"
    "No,Phone,,,,,\n"
)


class TestRealmCsv:
    def test_detect_realm_headers(self) -> None:
        headers = [
            "First Name",
            "Last Name",
            "Mobile Phone",
            "Home Phone",
            "Work Phone",
            "Primary Phone",
        ]
        assert detect_realm_headers(headers) is not None

    def test_detect_rejects_non_realm(self) -> None:
        assert detect_realm_headers(["name", "phone"]) is None
        assert detect_realm_headers(["First Name", "Last Name"]) is None

    def test_mobile_only_mode(self) -> None:
        provider = RealmCsvProvider(REALM_CSV, filter_mode=PhoneFilterMode.MOBILE_ONLY)
        candidates, errors = provider.parse_rows()
        phones = {c.phone_raw for c in candidates}
        assert phones == {"202-555-0141", "202-555-0155"}
        assert all(c.phone_type == "mobile" for c in candidates)
        assert any(e.reason == "no phone in selected mode" for e in errors)

    def test_primary_preferred_mode(self) -> None:
        provider = RealmCsvProvider(REALM_CSV, filter_mode=PhoneFilterMode.PRIMARY_PREFERRED)
        candidates, _errors = provider.parse_rows()
        by_name = {c.display_name: c for c in candidates}
        assert by_name["John Smith"].phone_type == "primary"
        assert by_name["John Smith"].phone_raw == "202-555-0141"
        assert by_name["MJ Jones"].phone_type == "mobile"

    def test_all_mode(self) -> None:
        provider = RealmCsvProvider(REALM_CSV, filter_mode=PhoneFilterMode.ALL)
        candidates, _errors = provider.parse_rows()
        john = [c for c in candidates if c.display_name == "John Smith"]
        assert len(john) == 3
        types = {c.phone_type for c in john}
        assert types == {"mobile", "primary", "home"}

    def test_malformed_rows_reported_not_raised(self) -> None:
        provider = RealmCsvProvider(REALM_CSV)
        _candidates, errors = provider.parse_rows()
        assert len(errors) == 1
        assert errors[0].row_number == 4

    def test_non_realm_csv_raises(self) -> None:
        provider = RealmCsvProvider("a,b,c\n1,2,3\n")
        with pytest.raises(ValueError, match="Realm"):
            provider.parse_rows()
        assert not provider.is_configured()

    def test_configured_when_valid(self) -> None:
        assert RealmCsvProvider(REALM_CSV).is_configured()

    @pytest.mark.asyncio
    async def test_fetch_recipients(self) -> None:
        provider = RealmCsvProvider(REALM_CSV)
        recipients = await provider.fetch_recipients()
        assert len(recipients) == 2
        assert all(r.source == "realm_csv" for r in recipients)


class TestGenericCsv:
    GENERIC = "member,phone\nJohn Smith,202-555-0141\nMary Jones,202-555-0147\n"

    @pytest.mark.asyncio
    async def test_explicit_mapping(self) -> None:
        provider = GenericCsvProvider(
            self.GENERIC, phone_column="phone", name_column="member"
        )
        assert provider.is_configured()
        recipients = await provider.fetch_recipients()
        assert len(recipients) == 2
        assert recipients[0].display_name == "John Smith"
        assert recipients[0].phone_raw == "202-555-0141"

    @pytest.mark.asyncio
    async def test_missing_phone_column_unconfigured(self) -> None:
        provider = GenericCsvProvider("a,b\n1,2\n", phone_column="phone")
        assert not provider.is_configured()
        assert await provider.fetch_recipients() == []

    @pytest.mark.asyncio
    async def test_rows_without_phone_skipped(self) -> None:
        csv_text = "phone\n\n202-555-0141\n"
        provider = GenericCsvProvider(csv_text, phone_column="phone")
        recipients = await provider.fetch_recipients()
        assert len(recipients) == 1


class TestRealmApi:
    def test_unconfigured(self) -> None:
        provider = RealmApiProvider()
        assert not provider.is_configured()
        assert "Awaiting ACS Realm partner API credentials" in provider.health_status()

    @pytest.mark.asyncio
    async def test_health_check_false(self) -> None:
        assert await RealmApiProvider().health_check() is False

    @pytest.mark.asyncio
    async def test_list_groups_raises_with_guidance(self) -> None:
        with pytest.raises(RealmApiUnavailableError, match="CSV export"):
            await RealmApiProvider().list_groups()

    @pytest.mark.asyncio
    async def test_fetch_recipients_raises_with_guidance(self) -> None:
        with pytest.raises(RealmApiUnavailableError, match="CSV export"):
            await RealmApiProvider().fetch_recipients()

    def test_configured_stub(self) -> None:
        config = RealmApiConfig(
            base_url="https://api.realm.example.test",
            client_id="id",
            client_secret="secret",
            church_site_id="site-1",
        )
        provider = RealmApiProvider(config)
        assert provider.is_configured()

    def test_config_encryption_round_trip(self) -> None:
        box = SecretBox("test-secret")
        config = RealmApiConfig(
            base_url="https://api.realm.example.test",
            client_id="id",
            client_secret="secret",
            church_site_id="site-1",
        )
        enc = config.serialize(box)
        assert b"secret" not in enc
        restored = RealmApiConfig.deserialize(box, enc)
        assert restored == config


class TestCsvEdgeCases:
    def test_realm_csv_with_bom(self) -> None:
        bom_csv = "\ufeff" + REALM_CSV
        provider = RealmCsvProvider(bom_csv)
        assert provider.is_configured()
        candidates, _errors = provider.parse_rows()
        assert len(candidates) == 2

    @pytest.mark.asyncio
    async def test_generic_csv_with_bom_phone_first(self) -> None:
        bom_csv = "\ufeffphone,name\n202-555-0141,John\n"
        provider = GenericCsvProvider(bom_csv, phone_column="phone", name_column="name")
        assert provider.is_configured()
        recipients = await provider.fetch_recipients()
        assert len(recipients) == 1

    @pytest.mark.asyncio
    async def test_generic_csv_short_rows_do_not_abort(self) -> None:
        csv_text = "phone,name\n202-555-0141\n202-555-0147,Mary\n"
        provider = GenericCsvProvider(csv_text, phone_column="phone", name_column="name")
        recipients = await provider.fetch_recipients()
        assert len(recipients) == 2
        assert recipients[0].display_name is None
        assert recipients[1].display_name == "Mary"

    def test_realm_csv_short_rows_do_not_abort(self) -> None:
        csv_text = (
            "First Name,Last Name,Mobile Phone\n"
            "John,Smith,202-555-0141\n"
            "Mary\n"
        )
        provider = RealmCsvProvider(csv_text, filter_mode=PhoneFilterMode.MOBILE_ONLY)
        candidates, errors = provider.parse_rows()
        assert len(candidates) == 1
        assert len(errors) == 1


class TestPastedCrlf:
    def test_crlf_paste_names_not_truncated(self) -> None:
        text = "John Smith 202-555-0141\r\nMary Jones 202-555-0147\r\n"
        results = extract_from_text(text)
        assert len(results) == 2
        names = sorted(r.display_name or "" for r in results)
        assert "John Smith" in names[0] or "John Smith" in names[1]
        assert any("Mary Jones" in n for n in names)

    def test_crlf_matches_lf_extraction(self) -> None:
        lf = "John Smith 202-555-0141\nMary Jones 202-555-0147\n"
        crlf = lf.replace("\n", "\r\n")
        lf_results = extract_from_text(lf)
        crlf_results = extract_from_text(crlf)
        assert [r.display_name for r in lf_results] == [r.display_name for r in crlf_results]
        assert [r.phone_raw for r in lf_results] == [r.phone_raw for r in crlf_results]
