"""Flash messages of a response: one is sent as ``{"message", "category"}``; several as
``{"messages": [...]}``, which the page (static/js/callbacks.js) lists below one another in one toast.

Inline (HX-Trigger ``flash`` event) or, with a redirect, in the ``flash_message`` cookie.
"""
import json
from urllib.parse import unquote

from server.core import responses


def _trigger(response) -> dict:
    return json.loads(response.headers["HX-Trigger"])["flash"]


def _cookie(response) -> dict:
    header = response.headers["set-cookie"]
    return json.loads(unquote(header.split("flash_message=", 1)[1].split(";", 1)[0]))


def test_single_flash_keeps_its_shape():
    response = responses.htmx_response(flash=responses.flash("Saved", "success"))

    assert _trigger(response) == {"message": "Saved", "category": "success"}


def test_list_of_one_is_a_single_flash():
    response = responses.htmx_response(flash=[responses.flash("Careful", "warning")])

    assert _trigger(response) == {"message": "Careful", "category": "warning"}


def test_several_flashes_are_sent_in_order():
    response = responses.htmx_response(flash=[responses.flash("First", "warning"), "Second"])

    assert _trigger(response) == {"messages": [
        {"message": "First", "category": "warning"},
        {"message": "Second", "category": "info"},
    ]}


def test_several_flashes_survive_a_redirect():
    response = responses.htmx_response(
        redirect=responses.URL("/somewhere"), flash=[responses.flash("First", "warning"), responses.flash("Second", "error")],
    )

    assert _cookie(response) == {"messages": [
        {"message": "First", "category": "warning"},
        {"message": "Second", "category": "error"},
    ]}
