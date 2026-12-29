from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from src.database.models import Game, Image, PortraitSelection
from src.game.state import PlayerState
from src.services.collection_service import CollectionService

pytestmark = [pytest.mark.integration]


def _service(db: Session, game_id: int) -> CollectionService:
    db.add(Game(game_id=game_id, initial_state={}))
    for kind, names in (
        ("character", ("Lin", "Noah", "Mira", "Rae")),
        ("item", ("Notebook",)),
        ("landmark", ("Studio",)),
    ):
        for name in names:
            db.add(Image(
                game_id=game_id, image_type=kind, entity_name=name, prompt_text="fixture",
                storage_type="local", storage_path=f"{game_id}/{kind}/{name.lower()}.png",
            ))
    db.flush()
    return CollectionService(db)


def test_collection_assembly_merges_entity_sources_cached_images_and_defaults(db_session: Session) -> None:
    state = PlayerState(
        player_name="Lin",
        character_settings={
            "age": {"age": 28},
            "gender": {"gender": "nonbinary"},
            "occupation": {"occupation": "architect"},
            "personality_traits": ["observant"],
            "relationships": {
                "key_people": [
                    {"name": "Mira", "role": "mentor", "relationship": "advisor"},
                    {"name": "Noah", "role": "duplicate source"},
                ]
            },
            "family": {
                "family_members": [
                    {"name": "Rae", "relationship": "sibling", "age": 25},
                    {"name": "Mira", "relationship": "duplicate source"},
                ]
            },
        },
    )
    state.characters = {
        "Noah": {
            "role": "colleague",
            "relationship_desc": "project partner",
            "affinity": 72,
            "age": 31,
            "personality_traits": ["calm"],
        }
    }
    state.items = {
        "Notebook": {
            "description": "A weathered field notebook",
            "importance": "high",
            "category": "document",
            "acquired_week": 4,
            "is_key_item": True,
            "metadata": {"source": "archive"},
        }
    }
    state.landmarks = {
        "Studio": {
            "description": "A bright shared studio",
            "category": "workplace",
            "importance": "high",
            "first_appear_week": 2,
            "appear_count": 3,
            "last_appear_week": 6,
            "is_key_location": True,
        }
    }

    collection = _service(db_session, 42).get_collection(42, state)

    assert (collection.game_id, collection.total_characters, collection.total_items, collection.total_landmarks) == (
        42,
        4,
        1,
        1,
    )
    characters = {character.name: character for character in collection.characters}
    assert set(characters) == {"Lin", "Noah", "Mira", "Rae"}
    for card in [*characters.values(), *collection.items]:
        assert card.image_fingerprint and len(bytes.fromhex(card.image_fingerprint)) == 32
    assert characters["Lin"].model_dump(exclude={"image_fingerprint"}) == {
        "name": "Lin",
        "role": "主角",
        "description": "28岁，nonbinary，architect",
        "affinity": 100,
        "age": 28,
        "gender": "nonbinary",
        "occupation": "architect",
        "personality_traits": ["observant"],
        "image_url": "/api/images/file/42/character/lin.png",
        "image_generated": True,
        "description_generated": True,
        "can_delete": False,
    }
    assert characters["Noah"].role == "colleague"
    assert characters["Noah"].description == "project partner"
    assert characters["Mira"].personality_traits == []
    assert characters["Rae"].role == "家庭成员"
    assert characters["Rae"].affinity == 80

    item = collection.items[0]
    assert item.image_url == "/api/images/file/42/item/notebook.png"
    assert item.image_generated is True
    assert item.description_generated is False
    assert item.metadata == {"source": "archive"}
    landmark = collection.landmarks[0]
    assert landmark.image_url == "/api/images/file/42/landmark/studio.png"
    assert landmark.image_generated is True
    assert landmark.context == ""
    assert landmark.is_key_location is True


def test_collection_assembly_keeps_player_only_response_shape_for_empty_sources(db_session: Session) -> None:
    state = PlayerState(player_name="Lin", character_settings={"player_name": "Ignored"})

    collection = _service(db_session, 7).get_collection(7, state)

    assert collection.game_id == 7
    assert collection.total_characters == 1
    assert collection.total_items == 0
    assert collection.total_landmarks == 0
    assert [character.name for character in collection.characters] == ["Lin"]
    assert collection.characters[0].image_url == "/api/images/file/7/character/lin.png"
    assert collection.items == []
    assert collection.landmarks == []


@pytest.mark.parametrize("chosen", [True, False])
@pytest.mark.parametrize("encoded", ["{", '{"batch_id":17,"slot_index":[3]}'])
def test_broken_portrait_cannot_replace_an_npc_or_promote_an_older_choice(
    db_session: Session, chosen: bool, encoded: str
) -> None:
    game_id = 93
    db = db_session
    db.add(Game(game_id=game_id, initial_state={}))
    db.flush()

    def add(name: str, key: str, path: str, primary: bool = False) -> Image:
        image = Image(
            game_id=game_id, image_type="character", entity_name=name, entity_key=key,
            prompt_text="fixture", is_primary=primary, storage_type="local",
            storage_path=f"{game_id}/character/{path}.png",
        )
        db.add(image)
        db.flush()
        return image

    add("陆明", "character_陆明", "old")
    add("友人", "npc_友人", "npc")
    selected = add("陆明", "player_main", "batch")
    unrelated = add("友人", "player_main", "other", True)
    if chosen:
        db.add(PortraitSelection(game_id=game_id, image_id=selected.image_id, is_user_selected=True))
        db.flush()
    for row in (selected, unrelated):
        db.connection().exec_driver_sql(
            "UPDATE images SET metadata_json=? WHERE image_id=?", (encoded, row.image_id)
        )
    db.expire_all()

    state = PlayerState(player_name="陆明", characters={"友人": {"name": "友人"}})
    cards = CollectionService(db).get_collection(game_id, state).characters
    urls = {card.name: card.image_url for card in cards if card.image_url}
    expected = {"友人": "/api/images/file/93/character/npc.png"}
    if not chosen:
        expected["陆明"] = "/api/images/file/93/character/old.png"
    assert urls == expected


def test_reading_the_collection_preserves_pending_updates(db_session: Session) -> None:
    service = _service(db_session, 42)
    row = db_session.query(Image).filter_by(game_id=42, entity_name="Notebook").one()
    row.prompt_text = "editing"
    row.metadata_json = {"origin_revision": 9}
    with db_session.no_autoflush:
        service.get_collection(42, PlayerState(items={"Notebook": {"name": "Notebook"}}))
    db_session.flush()
    db_session.refresh(row)
    assert row.prompt_text == "editing" and row.metadata_json == {"origin_revision": 9}
