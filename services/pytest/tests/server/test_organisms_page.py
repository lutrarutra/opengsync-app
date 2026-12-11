"""Organism pages (insiders): list, detail, create/edit, aliases, merge, delete; the searches every user may use."""
import json

from fastapi.testclient import TestClient

from opengsync_db import SyncSession, actions, models, queries as Q

from ..db.create_units import create_user, create_project, create_sample, organism
from ._http import assert_flash, assert_form_invalid, assert_htmx_redirect, delete, get, post_form, flash_cookie_payload

PREFIX = "/htmx/organisms"


def _payload(**overrides: object) -> dict[str, str]:
    data = {"name": "Axolotl", "scientific_name": "Ambystoma mexicanum", "tax_id": "8296", "verified": "on"}
    data.update({k: str(v) for k, v in overrides.items()})
    return {k: v for k, v in data.items() if v != "None"}


def test_pages_are_for_insiders(client: TestClient, session: SyncSession, insider_token: str, user_token: str):
    human = organism(session, "Human")
    session.commit()
    assert get(client, "/organisms/", insider_token).status_code == 200
    page = get(client, f"/organisms/{human.id}", insider_token)
    assert page.status_code == 200
    assert "Homo sapiens" in page.text and "hg38" in page.text
    assert get(client, "/organisms/", user_token).status_code in (302, 303, 403)
    assert get(client, f"{PREFIX}/render-table-page", user_token, htmx=True).status_code == 403


def test_table_lists_organisms_with_sample_counts(client: TestClient, session: SyncSession, user, insider_token: str):
    create_sample(session, user, create_project(session, user), organism_name="Mouse")
    session.commit()
    response = get(client, f"{PREFIX}/render-table-page", insider_token, htmx=True)
    assert response.status_code == 200
    assert "Mus musculus" in response.text and "mm10" in response.text


def test_query_and_search_match_aliases(client: TestClient, session: SyncSession, user_token: str):
    human = organism(session, "Human")
    session.commit()
    options = json.loads(get(client, f"{PREFIX}/query", user_token, params={"word": "hg38"}).text)["options"]
    assert options[0] == {"id": human.id, "name": "Human"}
    searched = json.loads(get(client, f"{PREFIX}/search", user_token, params={"word": "homo sap"}).text)["options"]
    assert searched[0]["id"] == human.id
    selected = json.loads(get(client, f"{PREFIX}/search", user_token, params={"selected_id": human.id}).text)["options"]
    assert [o["id"] for o in selected] == [human.id]


def test_create_organism_without_tax_id(client: TestClient, session: SyncSession, insider_token: str):
    response = post_form(client, f"{PREFIX}/create", _payload(name="Human-Mouse", scientific_name="", tax_id=""), token=insider_token)
    assert_htmx_redirect(response, "/organisms/")
    assert_flash(response, "Organism created!", "success")
    created = session.first(Q.organism.select(name="Human-Mouse"))
    assert created is not None and created.tax_id is None and created.scientific_name is None and created.verified


def test_create_refuses_names_that_are_aliases(client: TestClient, session: SyncSession, insider_token: str):
    organism(session, "Human")
    session.commit()
    response = post_form(client, f"{PREFIX}/create", _payload(name="HG-38", scientific_name="", tax_id=""), token=insider_token)
    assert_form_invalid(response, "alias of")
    response = post_form(client, f"{PREFIX}/create", _payload(name="Something", scientific_name="", tax_id="9606"), token=insider_token)
    assert_form_invalid(response, "already has this tax id")


def test_create_is_for_insiders(client: TestClient, user_token: str):
    response = post_form(client, f"{PREFIX}/create", _payload(), token=user_token)
    assert response.status_code == 403


def test_edit_verifies_and_keeps_old_name_as_alias(client: TestClient, session: SyncSession, insider_token: str):
    created = actions.get_or_create_organism(session, "axolotl")
    session.commit()
    response = post_form(client, f"{PREFIX}/{created.id}/edit", _payload(), token=insider_token)
    assert_htmx_redirect(response, f"/organisms/{created.id}")
    session.expire_all()
    edited = session.get_one(Q.organism.select(id=created.id))
    assert (edited.name, edited.scientific_name, edited.tax_id, edited.verified) == ("Axolotl", "Ambystoma mexicanum", 8296, True)
    assert actions.resolve_organisms(session, ["axolotl", "ambystoma mexicanum"]) == {
        "axolotl": created.id, "ambystoma mexicanum": created.id,
    }


def test_add_and_remove_alias(client: TestClient, session: SyncSession, insider_token: str):
    human, mouse = organism(session, "Human"), organism(session, "Mouse")
    session.commit()
    assert_htmx_redirect(post_form(client, f"{PREFIX}/{human.id}/aliases", {"alias": "T2T"}, token=insider_token), f"/organisms/{human.id}")
    taken = post_form(client, f"{PREFIX}/{mouse.id}/aliases", {"alias": "t2t"}, token=insider_token)
    assert "already an alias of 'Human'" in json.dumps(json.loads(taken.headers["HX-Trigger"]))
    assert_htmx_redirect(delete(client, f"{PREFIX}/{human.id}/aliases", insider_token, htmx=True, params={"key": "t2t"}), f"/organisms/{human.id}")
    session.expire_all()
    assert actions.resolve_organisms(session, ["T2T"]) == {}


def test_merge_moves_samples(client: TestClient, session: SyncSession, user, insider_token: str):
    sample = create_sample(session, user, create_project(session, user), organism_name="homo sapien")
    source = sample.organism
    session.commit()
    human = organism(session, "Human")
    source_id = source.id

    assert get(client, f"{PREFIX}/{source_id}/merge", insider_token).status_code == 200
    response = post_form(client, f"{PREFIX}/{source_id}/merge", {"target": str(human.id), "target-text": "Human"}, token=insider_token)
    assert_htmx_redirect(response, f"/organisms/{human.id}")
    assert "Merged 'homo sapien' into 'Human' (1 sample)" in (flash_cookie_payload(response) or {}).get("message", "")
    session.expire_all()
    assert session.get(models.Organism, source_id) is None
    assert session.get_one(Q.sample.select(id=sample.id)).organism_id == human.id
    assert actions.resolve_organisms(session, ["homo sapien"]) == {"homo sapien": human.id}


def test_merge_into_itself_is_invalid(client: TestClient, session: SyncSession, insider_token: str):
    human = organism(session, "Human")
    session.commit()
    response = post_form(client, f"{PREFIX}/{human.id}/merge", {"target": str(human.id), "target-text": "Human"}, token=insider_token)
    assert_form_invalid(response, "Select another organism")


def test_delete_only_without_samples(client: TestClient, session: SyncSession, user, insider_token: str):
    unused_id = session.save(Q.organism.create(name="Unused", verified=True), flush=True).id
    create_sample(session, user, create_project(session, user), organism_name="Mouse")
    session.commit()
    mouse_id = organism(session, "Mouse").id

    assert delete(client, f"{PREFIX}/{mouse_id}/delete", insider_token, htmx=True).status_code == 400
    assert_htmx_redirect(delete(client, f"{PREFIX}/{unused_id}/delete", insider_token, htmx=True), "/organisms/")
    session.expire_all()
    assert session.get(models.Organism, unused_id) is None


def test_sample_table_filters_by_organism(client: TestClient, session: SyncSession, insider_token: str, user_token: str):
    owner = create_user(session)
    project = create_project(session, owner)
    mouse_sample = create_sample(session, owner, project, organism_name="Mouse")
    human_sample = create_sample(session, owner, project, organism_name="Human")
    session.commit()
    mouse_id = organism(session, "Mouse").id

    response = get(client, "/htmx/samples/render-table-page", insider_token, htmx=True, params={"organism_id": mouse_id})
    assert response.status_code == 200
    assert mouse_sample.name in response.text and human_sample.name not in response.text
    assert get(client, "/htmx/samples/render-table-page", user_token, htmx=True, params={"organism_id": mouse_id}).status_code == 403
