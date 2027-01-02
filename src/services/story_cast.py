"""Save-scoped casting. A voice represents an identity, never a mood."""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from src.api.schemas import StoryCastUpdate
from src.database.models import Game, GameState, StoryCast
from src.services.story_import.archive import ARCHIVE_WEEK
from src.services import story_voice_design as design
from src.services.character_timbre import active_recipe, recipe
from src.services.minimax_voice_catalog import (
    MINIMAX_VOICES,
    canonical_voice_id,
    is_story_voice_supported,
)

Record = dict[str, Any]
Roster = dict[str, Record]


# Editorial estimates from the catalogue. Keep stylised/cartoon voices manual only.
@dataclass(frozen=True)
class Profile:
    gender: str
    low: int
    high: int
    traits: str
    pitch: str
    pace: float = 1.0


LABELS = {v.label: v.voice_id for v in MINIMAX_VOICES}
PROFILES = {
    LABELS[label]: profile
    for label, profile in {
        "聪明男童": Profile("男", 0, 12, "聪明 好奇", "清亮"),
        "可爱男童": Profile("男", 0, 12, "可爱 活泼", "明快", 1.04),
        "萌萌女童": Profile("女", 0, 12, "可爱 好奇", "明快"),
        "清澈邻家弟弟": Profile("男", 13, 19, "单纯 开朗", "清亮"),
        "率真弟弟": Profile("男", 13, 20, "率真 活泼", "明快", 1.04),
        "清脆少女": Profile("女", 13, 21, "活泼 开朗", "明快", 1.04),
        "温暖少女": Profile("女", 13, 21, "温柔 内向", "柔和"),
        "温润青年": Profile("男", 18, 34, "内敛 理性 温和", "温润", 0.98),
        "真诚青年": Profile("男", 18, 34, "真诚 热情", "清亮"),
        "不羁青年": Profile("男", 18, 34, "外向 不羁", "明快", 1.04),
        "精英青年音色": Profile("男", 22, 35, "冷静 果断", "低沉"),
        "柔和少女": Profile("女", 18, 28, "温柔 敏感", "柔和"),
        "温柔学姐": Profile("女", 19, 32, "温柔 内敛", "温润", 0.98),
        "淡雅学姐": Profile("女", 21, 35, "文静 淡雅 从容", "柔和"),
        "温暖闺蜜": Profile("女", 21, 35, "热情 开朗", "明快"),
        "御姐音色": Profile("女", 23, 38, "冷静 理性", "清亮"),
        "沉稳高管": Profile("男", 35, 120, "沉稳 强势 威严 严肃", "低沉", 0.95),
        "温润男声": Profile("男", 29, 120, "温和 儒雅 亲切", "温润", 0.98),
        "电台男主播": Profile("男", 32, 65, "从容 克制", "浑厚", 0.97),
        "播报男声": Profile("男", 35, 64, "严谨 理性", "清亮"),
        "成熟女性音色": Profile("女", 30, 60, "成熟 冷静", "温润"),
        "阅历姐姐": Profile("女", 34, 64, "理性 沉稳", "柔和", 0.97),
        "热心大婶": Profile("女", 41, 67, "热心 爽朗 热情", "明快"),
        "新闻女声": Profile("女", 32, 60, "严肃 干练", "清亮"),
        "搞笑大爷": Profile("男", 60, 120, "幽默 爽朗", "浑厚", 0.94),
        "花甲奶奶": Profile("女", 60, 120, "慈祥 温柔", "温润", 0.93),
    }.items()
}


def fingerprint(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def stage(age: Optional[int]) -> str:
    if age is None:
        return "unknown"
    return next(
        name
        for end, name in [
            (12, "child"),
            (17, "teen"),
            (34, "young"),
            (59, "middle"),
            (999, "senior"),
        ]
        if age <= end
    )


# Keep performance-heavy voices available for manual selection. A birthday
# alone should never turn a grandfather into a comedian or a witness into a host.
SPECIALTY = {
    LABELS["播报男声"]: "播音员|播报员",
    LABELS["新闻女声"]: "新闻主播|播音员|播报员",
    LABELS["电台男主播"]: "电台主播|主持人",
    LABELS["搞笑大爷"]: "幽默|风趣|诙谐|滑稽|喜剧演员|相声演员",
    LABELS["热心大婶"]: "爽朗|热心|大嗓门",
    LABELS["温暖闺蜜"]: "闺蜜|开朗|热情",
}

# These are tie-breakers, not overrides of an individual's own description.
ROLE_HINTS = (
    ("外公|外婆|爷爷|奶奶|父亲|母亲|老师|师傅", "温和 亲切 温柔 慈祥"),
    ("将军|统领|舰长|管家|长老|山君|校长|尚宫", "沉稳 威严 从容 成熟"),
    ("法官|律师|警官|侦探|医生|研究员|工程师", "理性 冷静 沉稳"),
)
STYLE_HINTS = {
    **dict.fromkeys(
        ("childrens_literature", "folktale_fairytale", "chinese_domestic_realism"),
        "亲切 温柔 温和",
    ),
    **dict.fromkeys(
        (
            "chinese_classic_saga",
            "chinese_mythic_journey",
            "historical_romance",
            "western_epic_fantasy",
            "norse_saga",
            "indian_epic_myth",
            "african_oral_epic",
        ),
        "沉稳 威严 从容 内敛",
    ),
    **dict.fromkeys(
        (
            "courtroom_drama",
            "police_procedural",
            "hardboiled_detective",
            "scifi_space_opera",
            "cyberpunk",
            "classic_whodunit",
        ),
        "冷静 理性 沉稳",
    ),
    **dict.fromkeys(
        (
            "gothic_horror",
            "gothic_romance",
            "psychological_suspense",
            "chinese_wuxia",
            "japanese_monogatari",
            "minimalist_fiction",
        ),
        "内敛 从容 沉稳 文静",
    ),
}


# Neutral choices for incomplete saves. Avoid deriving a character type from
# the catalogue's age midpoint when the story never supplied an age.
CONVERSATIONAL = {
    LABELS[label] for label in ("温润青年", "真诚青年", "温润男声", "淡雅学姐", "阅历姐姐")
}


def speaking_styles(groups: list[list[Record]], roster: Roster) -> dict[str, str]:
    """Read only explicit, named voice descriptions outside quoted speech."""
    names = {p["name"]: key for key, p in roster.items() if p.get("name")}
    if not names:
        return {}
    subject = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    pattern = re.compile(
        rf"({subject})(?:(?:的)?(?:声音|嗓音|语调|语气)(?:很|有些|听起来|从[^，。！？；]{{1,12}}[，,])?"
        r"(低沉|清亮|温润|柔和|不紧不慢|从容)|"
        r"(不紧不慢|慢条斯理|从容不迫)(?:地)?(?:说|问|答|开口|道))"
    )
    hints: dict[str, str] = {}
    for group in groups:
        for part in group:
            if part["speaker"] != "narrator" or "quote" in part:
                continue
            for m in pattern.finditer(part["text"]):
                hints.setdefault(names[m[1]], m[2] or m[3])
    return hints


def candidates(person: Record, used: set[str], narrator: str) -> list[str]:
    age = person["age"]
    description = person["description"]
    identity = str(person.get("identity_label") or person.get("name") or "")
    role = " ".join(hint for pattern, hint in ROLE_HINTS if re.search(pattern, identity))
    style = STYLE_HINTS.get(person.get("style", ""), "")
    # Prefer a conversational adult over a commanding one when little is known.
    if not role and not style and age is not None and age >= 35:
        style = "温和 温润 亲切 成熟"

    cue = person.get("speaking_style", "")

    def score(
        pair: tuple[str, Profile],
    ) -> tuple[int, bool, bool, bool, bool, bool, bool, float, str]:
        voice, profile = pair
        traits = profile.traits.split()
        # A relevant specialty needs positive evidence and wins over generic traits.
        direct = sum(t in description for t in traits) + 2 * (voice in SPECIALTY)
        center = (profile.low + min(65, profile.high)) / 2
        return (
            -direct,
            profile.pitch not in description,
            not (
                cue == profile.pitch
                or (
                    cue in {"不紧不慢", "慢条斯理", "从容不迫", "从容"}
                    and ("儒雅" in traits or "从容" in traits)
                )
            ),
            not any(t in role for t in traits),
            not any(t in style for t in traits),
            voice in used,
            age is None and voice not in CONVERSATIONAL,
            abs((age if age is not None else 32) - center),
            voice,
        )

    eligible = [
        (v, p)
        for v, p in PROFILES.items()
        if (not person["gender"] or p.gender == person["gender"])
        and (p.low <= age <= p.high if age is not None else 18 <= p.low < 60)
        and v != narrator
        and (v not in SPECIALTY or re.search(SPECIALTY[v], identity + " " + description))
    ]
    return [v for v, _ in sorted(eligible, key=score)]


def number(value: Any) -> Optional[int]:
    if isinstance(value, dict):
        value = value.get("age")
    match = re.fullmatch(r"(\d{1,3})岁?", str(value).strip())
    return int(match[1]) if match and int(match[1]) <= 120 else None


def people(state: Record, years: int = 0) -> Roster:
    settings = state.get("character_settings") or {}
    world = state.get("world_model_data")
    profiles = world.get("character_profiles") if isinstance(world, dict) else None
    family = settings.get("family") or {}
    if isinstance(family, list):
        family = {"members": family}
    relations = settings.get("relationships") or {}
    identities = (state.get("continuity_ledger") or {}).get("immutable_identities") or {}
    hero = state.get("player_name") or settings.get("name") or "主角"
    if isinstance(hero, dict):
        hero = hero.get("name") or "主角"
    rows: Roster = {name: dict(info) for name, info in identities.items() if isinstance(info, dict)}
    # Avoid spawning a second actor when the snapshot used an established alias.
    by_alias: dict[str, str] = {}
    for name, identity in rows.items():
        for alias in identity.get("aliases") or []:
            if isinstance(alias, str):
                by_alias[alias] = name if by_alias.get(alias, name) == name else ""
    relationships = state.get("relationships")
    if isinstance(relationships, dict):
        for name in relationships:
            if name and name not in by_alias:
                rows.setdefault(name, {})
    for name, info in (state.get("characters") or {}).items():
        if isinstance(info, dict):
            data = dict(info)
            # CharacterState used 25 for absent ages in legacy snapshots.
            if data.get("age") == 25 and "mood_stability" in data:
                data.pop("age")
            canonical = name if name in rows else by_alias.get(name) or name
            rows.setdefault(canonical, {}).update(data)
    for item in [
        *(relations if isinstance(relations, list) else relations.get("key_people") or []),
        *(family.get("family_members") or family.get("members") or []),
    ]:
        if isinstance(item, dict) and item.get("name"):
            rows.setdefault(item["name"], {}).update(
                {k: v for k, v in item.items() if v not in ("", None)}
            )
    rows[hero] = dict(
        gender=settings.get("gender"),
        age=settings.get("age") if settings.get("age") is not None else state.get("age"),
        personality_traits=settings.get("traits") or settings.get("personality_traits"),
        voice_description=settings.get("voice_description"),
        speech_style=settings.get("speech_style"),
        description=settings.get("description"),
        occupation=settings.get("occupation") or settings.get("profession"),
        temperament=settings.get("temperament"),
        personality=settings.get("personality"),
        aliases=["你", "主角"],
    )
    result: Roster = {}
    for name, row in rows.items():
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        key = "hero" if name == hero else fingerprint(name)[:20]
        role = str(row.get("relationship") or row.get("relation") or row.get("role") or "")
        desc = (
            " ".join(
                str(row.get(k) or "")
                for k in (
                    "voice_description",
                    "speech_style",
                    "description",
                    "relationship_desc",
                    "background",
                    "appearance",
                    "personality_traits",
                    "personality",
                    "temperament",
                    "roles",
                    "relationships",
                    "occupation",
                )
            )
            + " "
            + role
        )
        # Only supplement known speakers with repeated evidence, respecting
        # explicit biography and current-save chronology.
        profile = profiles.get(name) if isinstance(profiles, dict) else None
        if (isinstance(profile, dict) and isinstance(profile.get("evidence_count"), int)
                and profile["evidence_count"] >= 2 and not (row.get("voice_description") or row.get("speech_style"))):
            desc += f" {profile.get('speech_style', '')} {profile.get('behavioral_traits', '')}"
        gender = row.get("gender")
        if isinstance(gender, dict):
            gender = gender.get("gender") or gender.get("value")
        sex = {
            "male": "男",
            "female": "女",
            "m": "男",
            "f": "女",
            "男": "男",
            "女": "女",
            "男性": "男",
            "女性": "女",
        }.get(str(gender).lower(), "")
        # A biography often describes the actor's relatives. Only infer
        # demographics from labels and ages attached to the actor.
        labels = [role, name, *(v for v in (row.get("roles") or []) if isinstance(v, str))]
        for label in labels:
            if sex:
                break
            if re.search(r"妈妈|母亲|姐姐|妹妹|阿姨|奶奶|女儿|妻子|外婆|女友|女[孩性]", label):
                sex = "女"
            elif re.search(r"爸爸|父亲|哥哥|弟弟|叔叔|爷爷|儿子|丈夫|外公|男友|男[孩性]", label):
                sex = "男"
        age = number(row.get("age"))
        if age is None:
            age = number(row.get("age_baseline"))
        known_age = age is not None
        if age is None:
            bio = str(
                row.get("description") or row.get("appearance") or row.get("background") or ""
            ).strip()
            found = re.search(
                rf"(?:^|[，,。；;]|{re.escape(name)})\s*(?:今年|现年|年龄[：:]?|年仅|已)?(\d{{1,3}}|[二三四五六七八九]十)(多?)岁(?!的(?!{re.escape(name)}))",
                bio,
            )
            if found:
                token = found[1]
                age = (
                    number(token)
                    if token.isdigit()
                    else "零一二三四五六七八九".index(token[0]) * 10
                )
                known_age = age is not None and not found[2]
                if age is not None and found[2]:
                    age += 5
        if age is None:
            identity_labels = " ".join(labels)
            if re.search("爷爷|奶奶|外公|外婆|老年", identity_labels):
                age = 68
            elif re.search("爸爸|父亲|妈妈|母亲|阿姨|叔叔|中年", identity_labels):
                age = 48
            elif re.search("小学生|儿童|小孩", identity_labels):
                age = 8
        aliases = {name}
        for field in ("aliases", "relationships", "roles"):
            values = row.get(field)
            if isinstance(values, list):
                aliases.update(v for v in values if isinstance(v, str) and v)
        if role and len(role) <= 6:
            aliases.add(role)
        for group in ({"父亲", "爸爸", "爸"}, {"母亲", "妈妈", "妈"}):
            if aliases & group:
                aliases.update(group)
        if name != hero and len(name) > 1 and (age is None or age + years >= 18):
            aliases.update([name[0] + "总", name[0] + "老师", "老" + name[0]])
            if sex != "女":
                aliases.add(name[0] + "叔")
        result[key] = dict(
            name=name,
            aliases=sorted(aliases),
            gender=sex,
            age=min(120, age + years) if age is not None else None,
            known_age=known_age,
            description=desc,
            identity_label=" ".join([*labels, str(row.get("occupation") or "")]),
            style=str(state.get("narrative_style_id") or state.get("narrative_style") or ""),
        )
    return result


def owned(db: Session, user_id: int, game_id: int) -> tuple[Game, Optional[StoryCast]]:
    game = db.query(Game).filter_by(game_id=game_id, user_id=user_id).one_or_none()
    if game is None:
        raise HTTPException(404, "故事不存在")
    return game, db.get(StoryCast, game_id)


def save(db: Session) -> None:
    try:
        db.flush()
    except (StaleDataError, IntegrityError) as error:
        db.rollback()
        raise HTTPException(409, "配音已更新，请刷新后重试") from error


def public_sound(actor: Record, designed: bool) -> Record:
    sound = active_recipe(actor)
    if not sound:
        return {}
    current = actor.get("design", {}).get("status") if designed else None
    if current == "ready":
        custom = design.selected(actor, sound["phase"], preview=True)
        if custom:
            return dict(tone=sound["color"], pitch=custom["pitch"], design_status=current)
    return dict(
        design_status=current,
        tone=sound["color"], pitch=actor.get("active_pitch", sound["pitch"]),
        **sound.get("blend", {}),
    )


def view(row: Optional[StoryCast], design_max: int = 0) -> Record:
    actors = row.actors if row else {}
    limit = row.design_limit if row else 0
    settings = (dict(design_max=design_max, design_limit=limit, design_count=design.count(row) if row else 0)
                if design_max or limit else {})
    return dict(
        **settings,
        enabled=bool(row and row.enabled),
        revision=row.revision if row else 0,
        actors=[
            dict(
                id=k,
                name=a["name"],
                age=a["age"],
                voice_id=a.get("manual") or a["voice"],
                manual=bool(a.get("manual")),
                **public_sound(a, 0 < limit <= design_max),
                sample=a["sample"],
                suggestions=a["suggestions"],
            )
            for k, a in actors.items()
            if a.get("sample")
        ],
    )


def edit(db: Session, user_id: int, game_id: int, request: StoryCastUpdate) -> Record:
    _, row = owned(db, user_id, game_id)
    if not row:
        row = StoryCast(game_id=game_id, actors={}, revision=0, enabled=False)
        db.add(row)
    if request.revision != row.revision:
        raise HTTPException(409, "配音已更新，请刷新后重试")
    ceiling = design.allowance(db, user_id)
    if (sum([request.enabled is not None, bool(request.actor_id), request.design_limit is not None]) != 1
            or (request.voice_id is not None and not request.actor_id)):
        raise HTTPException(422, "请单独设置朗读模式、人物配音或音色设计人数")
    if request.design_limit is not None:
        if request.design_limit and (not row.enabled or request.design_limit > ceiling):
            raise HTTPException(403, "本存档未获相应音色设计额度")
        if request.design_limit and request.design_limit < design.count(row):
            raise HTTPException(422, "人数不能低于已使用的设计名额")
        row.design_limit = request.design_limit
    if request.enabled is not None:
        row.enabled = request.enabled
        if not request.enabled:
            row.design_limit = 0
    if request.actor_id:
        actors = deepcopy(row.actors)
        a = actors.get(request.actor_id)
        if not a or not a.get("sample"):
            raise HTTPException(404, "角色不存在")
        if request.voice_id is not None and not is_story_voice_supported(request.voice_id):
            raise HTTPException(422, "音色不可用")
        a["manual"] = canonical_voice_id(request.voice_id) if request.voice_id else None
        voice = a["manual"] or a["voice"]
        automatic = active_recipe(a)
        a["active_pitch"] = automatic["pitch"] if automatic else voice_pitch(actors, request.actor_id, voice)
        a.setdefault("pitches", {})[voice] = a["active_pitch"]
        row.actors = actors
    row.revision += 1
    save(db)
    return view(row, ceiling)


def voice_pitch(actors: Roster, key: str, voice: str) -> int:
    """Keep the same variant for previews, solo appearances and ensemble scenes."""
    claimed = set()
    for other_key, actor in actors.items():
        variants = actor.get("pitches", {})
        if other_key == key:
            if voice in variants:
                return int(variants[voice])
        elif voice in variants or voice in (actor.get("voice"), actor.get("manual")):
            claimed.add(variants.get(voice, 0))
    return next((pitch for pitch in (0, 2, -2, 1) if pitch not in claimed), 0)


# Require an explicit identification in narration. Nearby elders, kin and
# characters mentioned in another speaker's dialogue are not evidence.
SENIOR_INTRO = re.compile(
    r"(?:老者|老人|老翁|老妪|老妇人)(?:[，,][^，,。！？；：:]{1,12}){0,2}"
    r"[，,](?:正是|便是|原来是)([\u4e00-\u9fff]{2,16})(?=[。！？；，,：:]|$)"
)


def _identified_seniors(groups: list[list[Record]], roster: Roster) -> set[str]:
    result = set()
    for group in groups:
        for part in group:
            if part["speaker"] != "narrator" or "quote" in part:
                continue
            for match in SENIOR_INTRO.finditer(part["text"]):
                title = match[1]
                if "的" in title:
                    continue
                # A title may precede the name. Never assign the same introduction
                # to a second character whose name is a suffix of the first.
                keys = [k for k, p in roster.items() if title.endswith(p["name"])]
                if keys:
                    result.add(max(keys, key=lambda k: len(roster[k]["name"])))
    return result


def assign(
    roster: Roster, paragraphs: list[str], actors: Roster, narrator: str, *, position: int = 0
) -> Record:
    from src.services.story_dialogue import split

    narrator = canonical_voice_id(narrator)
    groups = split(paragraphs, roster)
    hints = speaking_styles(groups, roster)
    seniors = _identified_seniors(groups, roster)
    voices: Roster = {}
    # Reserve recurring voices before newcomers. Only consider people in this scene.
    speaking = {p["speaker"] for g in groups for p in g if p["speaker"] in roster}
    relevant = {"hero"} | speaking
    text = "".join(paragraphs)
    relevant.update(k for k, a in roster.items() if any(alias in text for alias in a["aliases"]))
    used = {a.get("manual") or a["voice"] for a in actors.values()}
    in_scene = {actors[k].get("manual") or actors[k]["voice"] for k in relevant if k in actors}

    speaking_voices = {
        actors[k].get("manual") or actors[k]["voice"] for k in speaking if k in actors
    }

    def rank(k: str) -> tuple[bool, bool, bool, int, bool, str]:
        return (
            k not in actors,
            k != "hero",
            k.startswith("extra:"),
            len(candidates(roster[k], set(), narrator)),
            k not in hints,
            k,
        )

    for key in sorted(relevant.intersection(roster), key=rank):
        p = {**roster[key], "speaking_style": hints.get(key, "")}
        previous = actors.get(key, {})
        # A legacy save may have a name but no biography. Only use an age
        # explicitly attached to this character, never a nearby person's age.
        if p["age"] is None:
            name = re.escape(p["name"])
            matched = re.search(
                rf"(\d{{1,3}})(多?)岁的{name}|{name}(?:今年|已经|年仅)(\d{{1,3}})(多?)岁", text
            )
            if matched:
                age = number(matched[1] or matched[3])
                if age is not None:
                    p = {**p, "age": age, "known_age": not (matched[2] or matched[4])}
        # A mere mention can reserve a voice before the character first speaks.
        # Keep the old phase for earlier chapters, including after reverse replay.
        if p["age"] is None:
            since = previous.get("senior_since")
            if not previous.get("sample") or since is not None:
                if key in seniors:
                    since = min(position, since) if since is not None else position
                    previous = {**previous, "senior_since": since}
                if since is not None and position >= since:
                    p = {**p, "age": 68, "known_age": False}
        phase = stage(p["age"])
        history = previous.get("history", {})
        options = candidates(p, used, narrator)
        # When all eligible voices are reserved, prefer sharing with a mentioned
        # character over a current speaker, and protect the lead's timbre last.
        lead = voices.get("hero", {}).get("voice")
        options.sort(key=lambda v: (v == lead, v in speaking_voices, v in in_scene))
        # Keep the actor throughout a life stage, even at the edge of a
        # profile's estimated range. Carry over a fitting voice between stages.
        if not options:
            # The only suitable profile may already be the selected narrator.
            options = candidates(p, used, "")
        auto = history.get(phase)
        if auto not in PROFILES:
            prior = previous.get("voice")
            if prior in options or (phase == "unknown" and prior in PROFILES):
                auto = prior
            else:
                auto = options[0] if options else narrator
        history[phase] = auto
        voice = previous.get("manual") or auto
        pitch = voice_pitch(actors, key, voice)
        pitches = {**previous.get("pitches", {}), voice: pitch}
        timbres = dict(previous.get("timbres", {}))
        sound = timbres.get(phase)
        if phase == "unknown" and not sound:
            sound = timbres.get(previous.get("current_phase"))
            if sound and sound["primary"] == auto:
                timbres[phase] = sound
        first_line = key in speaking and not previous.get("sample")
        if (not sound or sound["primary"] != auto or first_line) and auto in PROFILES and not key.startswith("extra:"):
            profile = PROFILES[auto]
            # The scoring pool already excludes unsuitable ages and specialties.
            alternatives = [
                v for v in candidates(p, set(), narrator)
                if v != auto and PROFILES[v].gender == profile.gender
                and max(PROFILES[v].low, profile.low) <= min(PROFILES[v].high, profile.high)
            ]
            sound = recipe(
                key, phase, p, auto, profile.gender, profile.pitch, alternatives, actors,
                voice_pitch(actors, key, auto), profile.pace,
            )
            timbres[phase] = sound
        if previous.get("manual"):
            sound = None
        if sound:
            pitch = sound["pitch"]
        # A narrator change may temporarily overlap a saved role. Never overwrite
        # the actor's original voice or its normal pitch to resolve that overlap.
        if voice == narrator and not pitch:
            pitch = -1
        in_scene.add(voice)
        if key in speaking:
            speaking_voices.add(voice)
        used.add(voice)
        voices[key] = dict(
            name=p["name"],
            voice=voice,
            pitch=pitch,
            pace=PROFILES[voice].pace if voice in PROFILES else 1.0,
        )
        if sound:
            if sound.get("blend"):
                voices[key]["blend"] = dict(sound["blend"])
            if "pace" in sound:
                voices[key]["pace"] = sound["pace"]
        if not key.startswith("extra:"):
            actors[key] = {
                **previous,
                "name": p["name"],
                "age": p["age"] if p.get("known_age") else None,
                "history": history,
                "voice": auto,
                "pitches": pitches,
                "active_pitch": pitch,
                "timbres": timbres,
                "current_phase": phase,
                "suggestions": list(dict.fromkeys([auto] + options))[:4],
            }
    plan = dict(groups=groups, voices=voices)
    remember_lines(actors, plan)
    return plan


def remember_lines(actors: Roster, plan: Record) -> None:
    for group in plan["groups"]:
        for part in group:
            if part["speaker"] in actors:
                actors[part["speaker"]].setdefault("sample", part["text"][:80])


def prepare(
    db: Session,
    user_id: int,
    context: Record,
    paragraphs: list[str],
    narrator: str,
    *,
    projected: Optional[Record] = None,
    revision: Optional[int] = None,
    lookup_only: bool = False,
) -> None:
    game, row = owned(db, user_id, context["game_id"])
    if not row or not row.enabled or row.revision != revision:
        raise HTTPException(409, "配音设置已更新，请刷新后重试")
    initial = dict(game.initial_state or {})
    state = projected
    day = context.get("day_index")
    # An imported chapter's week/round pair is a media address only. Cast it
    # before day zero, without bringing later characters or ages into the reading.
    if context.get("source_type") == "history_round" and context["week"] == ARCHIVE_WEEK:
        state = initial
        day = -1
    if state is None:
        query = db.query(GameState).filter(
            GameState.game_id == game.game_id, GameState.week <= context["week"]
        )
        if day is not None:
            saved_day = GameState.state_json["timeline"]["day_index"].as_integer()
            query = query.filter(or_(saved_day.is_(None), saved_day <= day)).order_by(
                saved_day.desc()
            )
        snapshot = query.order_by(GameState.week.desc(), GameState.state_id.desc()).first()
        state = dict(snapshot.state_json) if snapshot else initial
    years = max(0, day // 365 if day is not None else context["week"] // 52)
    data = {**initial, **state}
    if initial.get("age") is not None:
        data["age"] = initial["age"]
    if game.narrative_style_id:
        data["narrative_style_id"] = game.narrative_style_id
    roster = people(data, years)
    actors = deepcopy(row.actors)
    # Autosaves are pruned. Keep a minimal first-seen identity so later
    # chapters still recognise a recurring speaker without leaking future names.
    position = day if day is not None else context["week"] * 7
    for key, actor in actors.items():
        identity = actor.get("identity")
        if key not in roster and identity and identity["since"] <= position:
            p = dict(identity["person"])
            if p["age"] is not None:
                p["age"] = min(120, p["age"] + years - identity["years"])
            roster[key] = p
    plan = assign(roster, paragraphs, actors, narrator, position=position)
    context["cast_scope"] = row.scope
    context["cast_plan"] = plan
    if lookup_only:
        # Compute the same cache identity from a private actor snapshot. No
        # actor, dialogue sample or paid voice reservation is written here.
        design.plan_request(db, user_id, row, context, actors=actors)
        return
    formal = context["source_type"] != "recommended_prefetch"
    if any(not p["speaker"] for group in plan["groups"] for p in group):
        # Keep the original plan for job deduplication. Changing the narrator
        # or rate must not force another guess at who said a line.
        key = fingerprint([plan["groups"], sorted(plan["voices"])])
        context["dialogue_key"] = key
        context["speaker_choices"] = row.dialogue.get(key, {})
        if formal and key not in row.dialogue:
            row.dialogue = {**dict(list(row.dialogue.items())[-63:]), key: {}}
    if not formal:
        return
    for key in plan["voices"].keys() & actors.keys():
        actor = actors[key]
        if "identity" not in actor or actor["identity"]["since"] > position:
            actor["identity"] = dict(
                since=position, years=years, person={**roster[key], "description": ""}
            )
    if actors != row.actors:
        row.actors = actors
    design.plan_request(db, user_id, row, context)
    save(db)


def publish_samples(db: Session, context: Record) -> None:
    """Record only confirmed dialogue, fenced by the save and job lease."""
    key = context.get("dialogue_key")
    if not key:
        return
    row = db.get(StoryCast, context["game_id"])
    if (
        not row
        or not row.enabled
        or row.scope != context.get("cast_scope")
        or key not in row.dialogue
    ):
        return
    plan = context["cast_plan"]
    actors = deepcopy(row.actors)
    remember_lines(actors, plan)
    choices = {
        str(p["quote"]): p["speaker"]
        for group in plan["groups"]
        for p in group
        if "quote" in p and (p["speaker"] == "narrator" or p["speaker"] in plan["voices"])
    }
    if actors != row.actors or choices != row.dialogue[key]:
        db.query(StoryCast).filter_by(
            game_id=row.game_id, scope=row.scope, version=row.version
        ).update(
            {
                StoryCast.actors: actors,
                StoryCast.dialogue: {**row.dialogue, key: choices},
                StoryCast.version: row.version + 1,
            },
            synchronize_session=False,
        )
        db.expire(row)
