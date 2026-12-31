"""Routes answering text / files / bare Responses through the handler: what
the agent receives in graphql mode, what readiness says, and the pair with
the form codec (upload through #26, download through #16, bytes equal)."""

import base64
import re

from graphql import print_schema

from fastapi_mcp_neo.form_codecs import base64_uploads
from fastapi_mcp_neo.response_codecs import media_responses
from tests.support.apps import downloads_app

ZIP = b"PK\x03\x04\x14\x00\x08\x00\x08\xaa\x9b"
RAW_RESPONSE_PATHS = {"/notes/{name}", "/files/{file_id}", "/doc", "/report", "/events"}


def field_names(handler) -> set[str]:
    return set(re.findall(r"^\s{2}(\w+):", print_schema(handler.schema), re.M))


class TestWithoutACodec:
    async def test_raw_response_routes_stay_skipped_and_visible(self, make_handler):
        handler = make_handler(downloads_app())
        skipped = {s.path for s in handler.readiness().skips}
        assert RAW_RESPONSE_PATHS <= skipped
        assert "/page" not in skipped  # a String field needs no codec
        assert "page" in field_names(handler)

    async def test_string_field_via_response_class_carries_exact_text(self, make_handler):
        """``-> str`` with ``response_class=HTMLResponse`` needs no codec: the
        field is a String and the body is text — it used to answer
        ``String cannot represent value: {'_raw': …}``."""
        handler = make_handler(downloads_app())
        assert await handler.execute("query { docs { page } }") == {
            "data": {"docs": {"page": "<b>hi</b>"}}
        }

    async def test_mismatch_is_a_field_error_naming_both_sides(self, make_handler):
        from fastapi import FastAPI
        from fastapi.responses import PlainTextResponse

        from tests.support.models import ItemOut

        app = FastAPI()

        @app.get("/liar")
        def liar() -> ItemOut:
            return PlainTextResponse("# nope")  # type: ignore[return-value]

        handler = make_handler(app)
        # no tag → the path segment alone is the wrap
        result = await handler.execute("query { liar { liar { id name } } }")
        (err,) = result["errors"]
        assert err["extensions"]["code"] == "RESPONSE_MEDIA_TYPE_MISMATCH"
        assert err["extensions"]["declared"] == "ItemOut"
        assert err["extensions"]["content_type"] == "text/plain"
        assert "install a response codec" in err["message"]
        assert result["data"]["liar"]["liar"] is None


class TestWithACodec:
    async def test_text_is_exact_including_json_looking_text(self, make_handler):
        handler = make_handler(downloads_app(), response_codec=media_responses())
        result = await handler.execute('query { docs { note(name: "a") } }')
        assert result == {"data": {"docs": {"note": '# a\n\n{"looks": "like json"}'}}}

    async def test_file_is_a_payload_with_disposition_filename(self, make_handler, tmp_path):
        (tmp_path / "1.bin").write_bytes(ZIP)
        handler = make_handler(downloads_app(tmp_path), response_codec=media_responses())
        result = await handler.execute(
            "query { docs { download(file_id: 1) { filename media_type size data_base64 } } }"
        )
        assert result == {
            "data": {
                "docs": {
                    "download": {
                        "filename": "report.zip",
                        "media_type": "application/zip",
                        "size": len(ZIP),
                        "data_base64": base64.b64encode(ZIP).decode(),
                    }
                }
            }
        }

    async def test_bare_response_envelope_follows_the_actual_answer(self, make_handler):
        handler = make_handler(downloads_app(), response_codec=media_responses())
        q = "query { docs { doc %s { status media_type text json_body file { filename } } } }"
        as_json = (await handler.execute(q % '(format: "json")'))["data"]["docs"]["doc"]
        assert (as_json["status"], as_json["media_type"], as_json["json_body"]) == (
            200,
            "application/json",
            {"kind": "json"},
        )
        assert as_json["text"] is None and as_json["file"] is None
        as_text = (await handler.execute(q % '(format: "text")'))["data"]["docs"]["doc"]
        assert (as_text["media_type"], as_text["text"]) == ("text/plain", "plain")
        assert as_text["json_body"] is None

    async def test_jsonresponse_is_raw_json_and_audited(self, make_handler):
        handler = make_handler(downloads_app(), response_codec=media_responses())
        result = await handler.execute("query { docs { report } }")
        assert result == {"data": {"docs": {"report": {"rows": [1, 2]}}}}
        (degraded,) = [d for d in handler.readiness().degraded if d.path == "/report"]
        assert "response codec bridges the declared JSONResponse" in degraded.reason

    async def test_stream_is_declined_with_its_reason(self, make_handler):
        handler = make_handler(downloads_app(), response_codec=media_responses())
        (skip,) = [s for s in handler.readiness().skips if s.path == "/events"]
        assert skip.reason == "response codec declined GET /events (declared StreamingResponse)"

    async def test_accepted_202_is_boolean_with_the_status_in_the_description(self, make_handler):
        handler = make_handler(downloads_app(), response_codec=media_responses())
        sdl = print_schema(handler.schema)
        assert "accepted: Boolean" in sdl
        assert "Answers 202 Accepted (declared)" in sdl
        result = await handler.execute("mutation { docs { accepted } }")
        assert result == {"data": {"docs": {"accepted": True}}}


class TestRoundTripWithTheFormCodec:
    async def test_upload_then_download_bytes_equal(self, make_handler, tmp_path):
        """The pair: #26 on the way in, #16 on the way out."""
        handler = make_handler(
            downloads_app(tmp_path), form_codec=base64_uploads(), response_codec=media_responses()
        )
        payload = base64.b64encode(ZIP + b"payload").decode()
        uploaded = await handler.execute(
            "mutation($doc: FilePartInput!) { docs { upload(payload: $doc) "
            "{ status json_body } } }",
            variables={"doc": {"filename": "report.zip", "data_base64": payload}},
        )
        assert uploaded == {"data": {"docs": {"upload": {"status": 201, "json_body": {"id": 1}}}}}
        got = await handler.execute(
            "query { docs { download(file_id: 1) { filename media_type data_base64 } } }"
        )
        down = got["data"]["docs"]["download"]
        assert (down["filename"], down["media_type"]) == ("report.zip", "application/zip")
        assert base64.b64decode(down["data_base64"]) == ZIP + b"payload"
