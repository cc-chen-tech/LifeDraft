"""Exercise real request serialization from the scene services and real SQLite rows."""

import base64
import io

import pytest
from PIL import Image as Bitmap
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.ai.image_client import ImageClient
from src.database.models import Base, Game, Image, PortraitSelection, SceneImage
from src.game.round.illustration_service import RoundIllustrationService
from src.services.image_service import ImageService
from src.services.image_storage import ImageStorageService
from tests.test_minimax_image_generation_contract import MiniMaxCaptureServer

pytestmark = [pytest.mark.integration]

EXCERPT = "沈安和周芸在望海楼的窗口望向旧码头。"
STORY = EXCERPT + "当晚才在另一处遇见陈刚。"


def photo(shade):
    f = io.BytesIO()
    Bitmap.new("RGB", (168, 144), (shade, shade, shade)).save(f, "PNG")
    return f.getvalue()


def shades(body):
    return [
        Bitmap.open(io.BytesIO(base64.b64decode(item["image_url"].split(",")[1]))).getpixel((0, 0))[0]
        for item in body["images"]
    ]


class LocalSceneClient(ImageClient):
    def analyze_story_for_illustration(self, *args, **kwargs):
        return EXCERPT, "清晨，柔和侧光"


@pytest.fixture
def scene_setup(tmp_path, monkeypatch):
    monkeypatch.delenv("MINIMAX_E2E_LOCAL_IMAGE", raising=False)
    monkeypatch.setenv("MINIMAX_IMAGE_REVIEW_ENABLED", "false")
    storage = ImageStorageService(storage_type="local", local_path=tmp_path)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        db.add_all([Game(game_id=k, initial_state={}) for k in (1, 2)])
        for i, kind, name, key in (
            (1, "character", "沈安", "player_main"), (2, "character", "沈安", "player_main"),
            (3, "character", "周芸", "npc_1"), (4, "character", "陈刚", "npc_2"),
            (5, "location", "望海楼", "location_1"), (6, "location", "旧码头", "location_2"),
            (7, "character", "周芸", "npc_3"), (8, "character", "周芸", "npc_4"),
        ):
            path = f"{2 if i == 8 else 1}/{kind}/asset{i}.png"
            storage.get_full_path(path).parent.mkdir(exist_ok=True, parents=True)
            storage.get_full_path(path).write_bytes(photo(i * 10))
            db.add(Image(image_id=i, game_id=2 if i == 8 else 1, image_type=kind, entity_name=name,
                         entity_key=key, is_active=i != 7, is_primary=i == 1,
                         storage_path=path, prompt_text="asset"))
        db.flush()
        db.add(PortraitSelection(game_id=1, image_id=2, is_user_selected=True))
        for n, desc in ((1, "望海楼由木头搭起。"), (2, "周芸在旧码头等船。"),
                        (3, "陈刚在车站。"), (4, "望海楼旧版本。"), (6, "旧码头未来。")):
            path = f"1/round_scene/history{n}.png"
            storage.get_full_path(path).parent.mkdir(exist_ok=True, parents=True)
            storage.get_full_path(path).write_bytes(photo(100 + n))
            db.add(SceneImage(game_id=1, week=0, round_number=n, stage="event",
                              scene_description=desc, final_prompt="unused", storage_path=path,
                              source_key="superseded" if n == 4 else None))
        db.commit()
        with MiniMaxCaptureServer({"data": [{"b64_json": base64.b64encode(photo(200)).decode()}]}) as server:
            client = LocalSceneClient(api_key="local", base_url=server.base_url, model="MiniMax-H3-Image")
            yield db, storage, client, server
    engine.dispose()


def scene_args():
    return dict(game_id=1, week=0, round_number=5, stage="event", player_name="沈安",
                character_settings={"relationships": {"key_people": [{"name": "周芸"}]}},
                story_text=STORY)


@pytest.mark.parametrize("auto", [False, True])
def test_scene_uses_only_selected_cast_locations_and_live_earlier_frames(scene_setup, auto):
    db, storage, client, server = scene_setup
    if auto:
        RoundIllustrationService(client, storage, db)._generate_round_illustration_sync(
            **scene_args(), existing_images=[]
        )
    else:
        ImageService(db, client, storage).generate_round_scene_image(**scene_args())
    scene = db.query(SceneImage).filter_by(game_id=1, round_number=5).one()
    request, = server.requests_seen
    assert request["path"] == "/v1/images/edits"
    body = request["body"]
    assert shades(body) == [20, 30, 50, 60, 102, 101]
    assert scene.referenced_images == [2, 3, 5, 6]
    for number, name in enumerate(("沈安", "周芸", "望海楼", "旧码头", "前情", "前情"), 1):
        assert any(f"图{number}" in line and name in line for line in body["prompt"].splitlines())
    assert "这是同一个人物（IDENTICAL PERSON）" not in body["prompt"]
    assert "陈刚" not in body["prompt"] and "base64" not in scene.final_prompt


def test_opening_and_redraw_keep_base_frame_separate_from_identity(scene_setup):
    db, storage, client, server = scene_setup
    service = ImageService(db, client, storage)
    args = dict(game_id=1, story_text=STORY, character_settings={}, player_name="沈安")
    first = service.generate_opening_illustration(**args)
    assert shades(server.requests_seen[0]["body"]) == [20, 30, 50, 60]
    refreshed = service.regenerate_opening_illustration(
        **args, player_image_id=2, user_prompt="换成黄昏", current_illustration_id=first.image_id,
    )
    body = server.requests_seen[1]["body"]
    assert shades(body) == [200, 20, 30, 50, 60]
    assert "换成黄昏" in body["prompt"] and "底图" in body["prompt"]
    assert refreshed.metadata_json["reference_image_ids"] == [2, 3, 5, 6]


def test_round_redraw_reloads_references_and_skips_missing_assets(scene_setup):
    db, storage, client, server = scene_setup
    service = ImageService(db, client, storage)
    first = service.generate_round_scene_image(**scene_args())
    storage.get_full_path("1/location/asset5.png").unlink()
    service.regenerate_round_scene_image(
        game_id=1, round_number=5, current_scene_id=first.scene_id, story_text=STORY,
        player_name="沈安", character_settings={}, user_prompt="改成雨天", player_image_id=2,
    )
    body = server.requests_seen[-1]["body"]
    assert shades(body) == [200, 20, 30, 60, 102, 101]
    assert "改成雨天" in body["prompt"]


@pytest.mark.parametrize("excerpt", ["沈安回到云桥旧书店。", "黄昏的云桥旧书店，沈安在窗边。", "云桥旧书店即将打烊。"])
def test_same_place_without_gallery_reuses_only_that_places_live_scenes(scene_setup, excerpt):
    from src.services.image.scene_references import collect

    db, storage, _, _ = scene_setup
    for number, description in (
        (1, "黄昏，云桥旧书店准备打烊。"), (2, "沈安走进云桥旧书店。"),
        (3, "沈安去了南山旧书店。"), (4, "云桥旧书店，已重写。"), (6, "云桥旧书店将开张。"),
    ):
        db.query(SceneImage).filter_by(round_number=number).one().scene_description = description
    db.commit()
    refs = collect(db, storage, 1, excerpt, "沈安", slot=(0, 5))
    assert [r.label for r in refs.ordered] == ["主角 · 沈安", "前情 · 云桥旧书店", "前情 · 云桥旧书店"]
    assert shades({"images": [{"image_url": r.url} for r in refs.ordered]}) == [20, 102, 101]
    assert collect(db, storage, 1, "沈安在西山旧书店。", "沈安", slot=(0, 5)).ids == [2]
    assert len(collect(db, storage, 1, "沈安在西山旧书店。", "沈安", slot=(0, 5)).ordered) == 1


@pytest.mark.parametrize("change, expected", [
    ("actor", [20, 50, 60, 102, 101]),
    ("place", [20, 30, 60, 102, 101]),
    ("earlier", [20, 30, 50, 60, 101]),
    ("unrelated", [20, 30, 50, 60, 102, 101]),
])
def test_prefetch_rechecks_more_than_the_main_portrait(scene_setup, change, expected):
    from concurrent.futures import ThreadPoolExecutor
    from src.services.image.scene_prefetch import DailyScene, scene_prefetch

    db, storage, client, server = scene_setup
    args = scene_args()
    daily = DailyScene(1, 5, "2025-09-06", STORY, args["character_settings"], "沈安")
    service = ImageService(db, client, storage)
    staged = service.prepare_daily_scene(daily)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scene_prefetch.submit(daily, executor, lambda: staged)
    if change == "earlier":
        db.query(SceneImage).filter_by(round_number=2).one().source_key = "replaced"
    else:
        db.get(Image, {"actor": 3, "place": 5, "unrelated": 4}[change]).is_active = False
    db.commit()
    saved = service.generate_round_scene_image(**args, day_index=5, story_date=daily.story_date)
    assert len(server.requests_seen) == (1 if change == "unrelated" else 2)
    assert shades(server.requests_seen[-1]["body"]) == expected
    assert saved.referenced_images == [v // 10 for v in expected if v < 100]
