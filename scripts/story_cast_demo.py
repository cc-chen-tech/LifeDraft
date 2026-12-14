"""Render three comparable Mandarin readings. Local macOS speech by default."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from src.ai.narration_plan import build_legacy_narration_plan
from src.services.minimax_config import MiniMaxConfig
from src.services.minimax_story_tts_provider import MiniMaxTTSProvider
from src.services.story_cast import LABELS, assign, fingerprint, people
from src.services.story_cast_render import render_plan, render_scene

STORY = [
    "下班的时候，雨刚停。你把一封没拆的信揣进口袋，绕过积水，走进巷子尽头那家快要关门的照相馆。明天，整条巷子就要拆了。",
    "陈建国站在柜台后面，把一把铜钥匙推到你面前。陈建国问道：“林远，你真的想清楚了吗？接下这间店容易，重新找地方开起来，可就难了。”",
    "你说：“我想好了。不过今天来，是想请您再帮我洗一卷照片。这是我爸留下的最后一卷胶片。”",
    "陈总低声说：“都过去十年了，胶片保存得不好，恐怕什么都看不见。你别抱太大希望。”",
    "挂在门上的铜铃响了。苏晴收起伞，手里提着一个小小的纸盒，头发湿漉漉地贴在额头上。",
    "苏晴惊讶地问：“你怎么还在这儿？车站那边都开始检票了。你连行李都没带，该不会又想一个人偷偷决定吧？”",
    "你回答：“我把票退了。我想留下来，先把店搬到河对岸去。那边有间带天窗的旧仓库，租金刚好够。”",
    "苏晴生气地说：“你昨天还答应我，遇到大事要一起商量的。连地方都看好了，怎么就没想过给我打个电话？”",
    "里屋忽然传来一阵小跑声。小满举着一张相纸，踮起脚尖，把它放在柜台中央。",
    "小满高兴地喊：“快看，快看！这里有一只小狗！它嘴里叼着一只鞋，和咱们门口那只长得一模一样！”",
    "王阿姨笑着说：“那是小远小时候养的狗。那年夏天，它把全巷子晾在外头的拖鞋都叼回家了，一双都没凑齐。”",
    "照片上的巷子很窄，梧桐树还小。树下站着一个年轻男人，举着一架旧相机，对着橱窗里的倒影。他身边的男孩正伸手去够快门。",
    "陈建国说：“这卷早就洗好了。你父亲交代过，哪天你愿意再拿起相机，就把照片交给你。信，也是他留下的。”",
    "你哽咽着说：“我一直以为，他不喜欢我拍照。那年我考上摄影系，他连一句恭喜都没有说。”",
    "王阿姨低声说：“他那天跑了三家店，想给你挑一台好相机。回来的路上，他坐在台阶上，翻了一晚上说明书。”",
    "你打开信封。里面只有一张手绘的平面图。一扇朝北的天窗，一排架子，一间暗房。图纸的右下角，是河对岸那座仓库的地址。",
    "苏晴轻声问：“你刚才说，那地方的钥匙，拿到了吗？”",
    "你说：“拿到了。可是，我还没问你，愿不愿意和我一起去看看？”",
    "苏晴笑着说：“那就走吧。先说好，靠窗的那张桌子得留给我。还有，以后退票之前，先问我一声。”",
    "小满开心地问：“我也能去吗？我想给那只小狗拍张照片。这一次，我一定让它把鞋放下。”",
    "陈建国笑道：“等一等。搬走之前，咱们先在这儿拍最后一张合影。”",
    "你把相机架在街对面，按下定时快门。十秒钟，足够你跑过那条熟悉的巷子，站到他们中间。这一次，照片里的人，一个也没有少。",
]
STATE = dict(
    player_name="林远",
    age=26,
    character_settings={"gender": "男"},
    characters={
        "陈建国": dict(age=46, gender="男", description="沉稳 威严"),
        "苏晴": dict(age=24, gender="女", description="温柔 敏感"),
        "王阿姨": dict(age=53, gender="女", description="热情 爽朗"),
        "小满": dict(age=7, gender="女", description="活泼"),
    },
)
NARRATOR = LABELS["新闻女声"]


class LocalSpeech:
    """Substitute Mandarin system voices at the socket boundary for offline QA."""

    def __init__(self, voices):
        self.voices = voices
        self.calls = 0

    def synthesize_to_file(self, payload, output_path, on_progress=None):
        self.calls += 1
        settings = payload["voice_setting"]
        voice = self.voices[settings["voice_id"]]
        name = voice + " (中文（中国大陆）)" if voice != "Tingting" else voice
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "sample.aiff"
            subprocess.run(
                [
                    "say",
                    "-v",
                    name,
                    "-r",
                    str(round(174 * settings["speed"])),
                    "-o",
                    str(source),
                    payload["text"],
                ],
                check=True,
                timeout=30,
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-i",
                    str(source),
                    "-ar",
                    "32000",
                    "-ac",
                    "1",
                    "-b:a",
                    "128k",
                    str(output_path),
                ],
                check=True,
                timeout=30,
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument(
        "--minimax", action="store_true", help="Use configured billed MiniMax synthesis"
    )
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    cache = args.out / ("minimax-cache" if args.minimax else "local-cache")
    provider = MiniMaxTTSProvider(
        config=MiniMaxConfig.from_env(
            env=None if args.minimax else {}, voice_asset_dir=cache
        )
    )
    cast = assign(people(STATE), STORY, {}, NARRATOR)
    voices = {
        "林远": "Eddy",
        "苏晴": "Flo",
        "王阿姨": "Grandma",
        "陈建国": "Reed",
        "小满": "Sandy",
    }
    local = LocalSpeech(
        {
            NARRATOR: "Tingting",
            **{v["voice"]: voices[v["name"]] for v in cast["voices"].values()},
        }
    )
    if not args.minimax:
        provider.websocket_client = local
    elif not provider.config.api_key or provider.config.local_audio_enabled:
        raise SystemExit("Set MINIMAX_API_KEY and disable local audio fixtures")
    context = dict(
        text="\n\n".join(STORY),
        paragraphs=STORY,
        cast_plan=cast,
        narration_plan=build_legacy_narration_plan(STORY),
    )
    scenes, _ = render_plan(context, NARRATOR, 1)
    report = {
        "source": "MiniMax" if args.minimax else "macOS say (substitute voices)",
        "plan": cast,
        "runs": [],
    }
    for mode in ["A-single", "B-cast", "C-expressive"]:
        started = time.monotonic()
        paths = []
        first = None
        calls = local.calls
        for text, scene in zip(STORY, scenes):
            if mode == "A-single":
                scene = [
                    dict(
                        text=text,
                        voice=NARRATOR,
                        speed=1,
                        emotion="calm",
                        pause_after_ms=0,
                    )
                ]
            elif mode == "B-cast":
                scene = [
                    dict(p, speed=1, emotion="calm", pause_after_ms=0) for p in scene
                ]
            asset = render_scene(
                provider,
                dict(text=text, text_hash=fingerprint(["paragraph", scene])),
                scene,
                NARRATOR,
                1,
                None,
            )
            paths.append(asset.storage_path)
            if first is None:
                first = time.monotonic() - started
        audio = provider.assemble_scenes(
            paths, dict(text_hash=fingerprint(paths)), NARRATOR, 1
        )
        shutil.copyfile(
            cache / Path(audio.storage_path).name, args.out / (mode + ".mp3")
        )
        item = dict(
            mode=mode,
            duration_ms=audio.duration_ms,
            first_paragraph_s=first,
            elapsed_s=time.monotonic() - started,
            characters=sum(map(len, STORY)),
            local_calls=local.calls - calls,
        )
        print(item, flush=True)
        report["runs"].append(item)
        (args.out / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )


if __name__ == "__main__":
    main()
