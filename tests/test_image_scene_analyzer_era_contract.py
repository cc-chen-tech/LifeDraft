"""Scene analyzer era consistency contract tests."""

from types import SimpleNamespace

import openai
import pytest

from src.ai.image_prompt_builder import DeepSeekPromptEnhancer

pytestmark = [pytest.mark.unit]


class _FakeChatCompletions:
    def __init__(self, captured, content: str):
        self._captured = captured
        self._content = content

    def create(self, **kwargs):
        self._captured["messages"] = kwargs["messages"]
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=self._content), finish_reason="stop"
                ),
            ]
        )


class _FakeOpenAI:
    def __init__(self, captured, content: str):
        self.chat = SimpleNamespace(completions=_FakeChatCompletions(captured, content))


def _patch_scene_analyzer(monkeypatch, content: str):
    captured = {}
    # Each scenario needs its own fake response even when credentials match.
    monkeypatch.setattr(DeepSeekPromptEnhancer, "_clients", {})

    monkeypatch.setattr(
        "src.ai.image_prompt_builder.get_scene_analyzer_config",
        lambda: ("test-key", "https://example.invalid", "test-model"),
    )
    monkeypatch.setattr(
        openai,
        "OpenAI",
        lambda **_: _FakeOpenAI(captured, content),
    )
    return captured


def test_ancient_scene_analyzer_prompt_contains_visual_era_red_line(monkeypatch) -> None:
    captured = _patch_scene_analyzer(
        monkeypatch,
        "【场景描述】林见微在汴京茶楼听闻旧案\n"
        "【画面构图】木桌、油灯、茶盏，窗外是汴京街巷\n"
        "【氛围】悬疑",
    )

    DeepSeekPromptEnhancer().analyze_story_for_illustration(
        story_text="林见微在北宋汴京的思源茶楼听闻旧案。",
        character_info={"name": "林见微", "gender": "女", "age": 25, "era": "北宋汴京，古代中国"},
    )

    prompt_text = "\n".join(message["content"] for message in captured["messages"])
    assert "画面时代红线" in prompt_text
    assert "羽绒服" in prompt_text
    assert "咖啡厅" in prompt_text
    assert "人物服装必须是日常便装（衬衫、T恤、外套、牛仔裤等）" not in prompt_text


def test_ancient_scene_analyzer_rejects_modern_visual_output(monkeypatch) -> None:
    _patch_scene_analyzer(
        monkeypatch,
        "【场景描述】雪夜中，林见微在公路旁的小餐馆歇脚\n"
        "【画面构图】她穿黑色羽绒服，旁边有电暖器和钥匙\n"
        "【氛围】宁静",
    )

    scene_desc, illustration_prompt = DeepSeekPromptEnhancer().analyze_story_for_illustration(
        story_text="林见微在北宋汴京的思源茶楼外拓印印章，听茶客议论旧案。",
        character_info={"name": "林见微", "gender": "女", "age": 25, "era": "北宋汴京，古代中国"},
    )

    combined = scene_desc + illustration_prompt
    assert "羽绒服" not in combined
    assert "电暖器" not in combined
    assert "公路" not in combined
    assert "小餐馆" not in combined


@pytest.mark.parametrize("era", ["2026年，江南小镇", "现代", "2026"])
@pytest.mark.parametrize(
    "wrong_scene",
    [
        "清晨古驿站院落，年轻旅人整理书箱，准备踏上官道。",
        "清晨陈澄乘高铁去上海，打开电脑准备汇报。",
    ],
)
def test_scene_must_come_from_current_story(monkeypatch, era, wrong_scene):
    captured = _patch_scene_analyzer(
        monkeypatch,
        f"【场景描述】{wrong_scene}\n【画面构图】马匹在院落中\n【氛围】诗意",
    )
    story = "清晨，陈澄在桥头的修表摊前停下。顾长庚把镊子搁下，递过一张旧纸。"
    scene, prompt = DeepSeekPromptEnhancer().analyze_story_for_illustration(
        story,
        {"name": "陈澄", "era": era},
    )

    assert scene == story and story in prompt
    assert wrong_scene not in prompt and "马匹" not in prompt
    system = captured["messages"][0]["content"]
    assert "现代/当代背景" in system
    assert "官道" not in system and "驿站" not in system


@pytest.mark.parametrize(
    ("era", "excerpt"),
    [
        ("古代北宋", "林见微在汴京茶楼里摊开旧案卷宗"),
        ("2026年洛阳", "江华在古驿站遗址用手机拍下说明牌"),
        ("现代人穿越到唐朝", "叶秋站在官道边，扶正了肩头的书箱"),
        ("2026", "Chen lifted the watch from the counter"),
    ],
)
def test_only_the_selected_excerpt_and_visual_styles_reach_prompt(monkeypatch, era, excerpt):
    _patch_scene_analyzer(
        monkeypatch,
        f"【场景描述】{excerpt}\n【画面构图】平视、侧光、另添金殿皇帝\n【氛围】宁静、车站人潮",
    )
    story = f"雨慢慢停了。{excerpt}。天边挂着一弯月亮。"
    scene, prompt = DeepSeekPromptEnhancer().analyze_story_for_illustration(
        story,
        {"name": "主角", "era": era},
    )
    assert scene == excerpt and excerpt in prompt
    assert "侧光" in prompt and "宁静" in prompt
    assert "金殿皇帝" not in prompt and "车站人潮" not in prompt


@pytest.mark.parametrize("grounded", [False, True])
def test_prefetched_scene_and_foreground_share_the_same_grounding(monkeypatch, grounded):
    from unittest.mock import Mock

    from src.services.image.scene_service import SceneImageService
    from src.services.image.style_manager import style_manager

    monkeypatch.setattr(style_manager, "_game_palettes", {})
    selection = "陈澄在桥头修表，沈知夏递上钥匙。"
    story = selection + "下午陈澄回家去找周芸。"
    proposed = selection if grounded else "清晨古驿站院落，年轻旅人整理书箱，准备踏上官道。"
    _patch_scene_analyzer(monkeypatch, f"【场景描述】{proposed}")
    client = Mock()
    client.analyze_story_for_illustration = DeepSeekPromptEnhancer().analyze_story_for_illustration
    client.generate_image.side_effect = lambda **kwargs: (b"png", kwargs["prompt"])
    service = SceneImageService(Mock(), image_client=client, storage_service=Mock())
    for speculative in (True, False):
        rendered = service.render_round_scene(
            game_id=585,
            story_date="2026-08-14",
            story_text=story,
            player_name="陈澄",
            player_image_id=None,
            week=40,
            character_settings={
                "era": {"year": 2026, "era_description": "江南小镇"},
                "world": {"world_description": "老街有一座明朝石桥。"},
                "family": {"family_members": [{"name": "周芸"}]},
            },
            get_player_image_func=None,
            speculative=speculative,
        )
        assert rendered.description == (selection if grounded else story)
        if grounded:
            assert "周芸" not in rendered.prompt
        assert "现代/当代背景" in rendered.prompt
        assert "2026-08-14" in rendered.prompt
        assert "当地季节" in rendered.prompt
        assert "初冬" not in rendered.prompt
        assert "驿站" not in rendered.prompt and "官道" not in rendered.prompt


def test_scene_preserves_faces_without_locking_the_portrait_outfit(monkeypatch):
    from unittest.mock import Mock

    from src.services.image.appearance_anchor import CharacterAppearanceAnchor
    from src.services.image.scene_service import SceneImageService
    from src.services.image.style_manager import style_manager

    monkeypatch.setattr(style_manager, "_game_palettes", {})
    text = "江蓝站在面馆门口，手里提着保温袋。"
    client = Mock()
    client.analyze_story_for_illustration.return_value = (text, text)
    client.edit_image.return_value = [(b"png", "prompt")]
    service = SceneImageService(Mock(), image_client=client, storage_service=Mock())
    anchor = CharacterAppearanceAnchor(
        name="江蓝", face_shape="鹅蛋脸", typical_outfit="冬季厚呢大衣",
    )
    monkeypatch.setattr(service, "_get_appearance_anchor", lambda _: anchor)
    rendered = service.render_round_scene(
        game_id=587, story_text=text, player_name="江蓝", player_image_id=9, week=0,
        character_settings={"story_origin": {"start_date": "2026-01-01", "era_description": "江南小镇"}},
        get_player_image_func=lambda *_: ("portrait", 9),
        story_date="2026-08-14",
    )
    assert "2026-08-14" in rendered.prompt and "2026-01-01" not in rendered.prompt
    assert "鹅蛋脸" in rendered.prompt and "厚呢大衣" not in rendered.prompt
    assert "早春" not in rendered.prompt
    assert "厚呢大衣" in anchor.build_prompt_segment()
    # The image provider truncates prompts. Keep the scene, date and location first.
    prefix = client.edit_image.call_args.kwargs["prompt"][:300]
    assert text in prefix and "江南小镇" in prefix
    assert "2026-08-14" in prefix and "炎热" in prefix


@pytest.mark.parametrize("value", [None, "2026-02-30", "2026-08-14 换成冬天", "20260814"])
def test_wardrobe_never_invents_dates_or_seasons(value):
    from config.prompts._helpers import scene_wardrobe_guidance

    hint = scene_wardrobe_guidance(value)
    assert "2026" not in hint and "换成冬天" not in hint
    assert "故事日期" not in hint
    assert "正文" in hint


def test_scene_and_round_use_canonical_origin_over_an_old_era():
    from config.prompts._helpers import _build_image_era_constraints
    from src.game.round.illustration_service import RoundIllustrationService
    from src.services.image.scene_service import SceneImageService

    settings = {
        "story_origin": {"start_date": "2026-08-13", "era_description": "江南小镇"},
        "era": {"year": 960, "era_name": "北宋"},
    }
    assert "现代/当代背景" in _build_image_era_constraints(settings, "zh")
    scene = object.__new__(SceneImageService)
    illustration = object.__new__(RoundIllustrationService)
    assert scene._build_char_info(settings, "林岚")["era"] == "2026年 江南小镇"
    assert illustration._extract_era_from_settings(settings) == "2026年 江南小镇"
