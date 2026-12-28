"""Scene image service - 场景插画生成服务."""

import base64
import logging
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import String, cast
from sqlalchemy.orm import Session

from config.prompts._helpers import (
    _build_image_era_constraints,
    scene_era_label,
    scene_redraw_prompt,
    scene_wardrobe_guidance,
)
from src.ai.image_client import ImageClient
from src.ai.image_config import DEFAULT_EDIT_NEGATIVE_PROMPT
from src.ai.image_exceptions import (ContentInspectionError,
                                     ImageGenerationError,
                                     ImageProviderError)
from src.database.models import Image as ImageModel
from src.database.models import SceneImage
from src.services.image import (ImageContentError,
                                ImageProviderServiceError,
                                ImageServiceError)
from src.services.image import scene_references
from src.services.image.appearance_anchor import CharacterAppearanceAnchor
from src.services.image.ownership import ImageWriteConflict, StoredImage, delete_unreferenced_file
from src.services.image.style_manager import style_manager
from src.services.image_storage import ImageStorageService

from src.observability.diagnostics import diagnostic_context, emit_diagnostic
from src.services.image.scene_prefetch import DailyScene, RenderedScene, scene_prefetch
from src.services.image.scene_source import (SceneSourceGuard, SceneVersionConflict, commit_scene, saved_scene_state,
                                             scene_source)
from src.services.portrait_selection import selected_portrait

logger = logging.getLogger(__name__)


def _opening_date(settings: Dict[str, Any]) -> Optional[str]:
    origin = settings.get("story_origin")
    start = (origin.get("start_date") if isinstance(origin, dict) else None) or settings.get("start_date")
    return start if isinstance(start, str) else None


def _opening_constraints(settings: Dict[str, Any]) -> str:
    return scene_wardrobe_guidance(_opening_date(settings)) + "\n" + _build_image_era_constraints(settings, "zh")


class SceneImageService:
    """场景插画生成服务"""

    # 场景编辑专用反向提示词（比默认更强，包含场景特定约束）
    SCENE_EDIT_NEGATIVE_PROMPT = (
        DEFAULT_EDIT_NEGATIVE_PROMPT
        + "，半身像，特写，裁剪，多人重叠，人物缺失，遗漏人物"
        + "，禁止科幻元素，禁止赛博朋克，禁止全息投影，禁止发光效果，禁止未来科技"
    )

    # 场景插画提示词模板 - 优化版本（更细致的描述）
    SCENE_PROMPT_TEMPLATE = """电影感故事场景插画，高质量，细节丰富。

【场景描述】
{scene_desc}

【时代背景】
{era}
{era_constraints}

【人物清单 - 以下所有人物必须在场景中同时出现】
{character_manifest}
- 要求：以上列出的每一个人物都必须在画面中清晰可见，不得遗漏任何一人
- 位置安排：如果有多个人物，必须在画面中分配不同的空间位置（左侧、右侧、中间、前景、背景等），避免重叠遮挡

【画面构图】
- 构图：电影级构图，视觉焦点明确，景深自然
- 人物位置：黄金分割点或画面中心偏左/右，避免呆板居中
- 镜头角度：略高于人物视线的俯视角度，增强代入感
- 多人物安排：如果有多个人物，必须在画面中分配不同位置，确保每个人物都完整可见

【光线与氛围】
{lighting_desc}
- 主光源：自然光或场景光源，方向明确
- 阴影：层次分明，柔和过渡，面部阴影不掩盖特征
- 光比：适中，保留亮部和暗部细节

{illustration_prompt}

【色彩调性】
{color_palette}

【风格约束 - 写实主义（严格遵守）】
- 写实摄影风格：画面必须是真实世界的自然呈现，禁止任何科幻、奇幻、超现实元素
- 禁止赛博朋克：人物不得穿金属质感服装、电路纹理衣物、发光装饰、机械义肢、电子眼
- 禁止全息投影：画面中不得出现全息屏幕、悬浮信息面板、全息建筑线框、AR投影
- 禁止发光效果：人物眼睛不得发红光/蓝光/紫光，禁止任何发光物体、霓虹光效人物轮廓、身体发光
- 禁止未来科技：不得出现飞行汽车、科幻飞行器、高科技机械、喷气背包、悬浮载具
- 禁止奇幻元素：精灵耳朵、魔法光环、异色瞳（非自然色）、翅膀、角、鳞片
- 禁止超现实：多重曝光、surrealist变形、非自然比例、抽象几何入侵
- 禁止品牌Logo：不得出现星巴克（绿色美人鱼）、麦当劳（金色M）、苹果（被咬苹果）、耐克（对勾）、阿迪达斯（三道杠）、可口可乐（红色波浪）、肯德基（KFC）、华为、小米等任何真实商业品牌标识或标志性配色
- 人物服装：服装、鞋履与配饰符合所选场景的时代、职业和活动
- 背景环境：真实城市/街道/室内/自然场景，自然光线，禁止科幻城市天际线、禁止全息投影叠加、禁止悬浮建筑
- 人物比例：必须符合真实人类比例，禁止九头身、过大眼睛等非自然比例

【人物面部一致性 - 最高优先级，绝对不可违反】
- 逐人匹配各自的参考肖像，只把主角的外貌特征用于主角。人物之间不能互换五官或共用一张脸。
- 必须保持：完全相同的脸型轮廓、完全相同的五官比例和位置、完全相同的眼型/鼻型/嘴型、完全相同的发型（包括发际线、刘海方向、发梢形态）、完全相同的肤色和肤质
- 仅允许改变：姿势、角度、表情、服装、所处环境
- 绝对禁止：改变任何面部结构、改变任何五官形状、换脸成另一个人、与其他人物面部混淆
- 如果场景中有多个不同人物，每个人物必须有明显不同的面部特征（不同脸型、不同五官、不同发型、不同肤色、不同身高体型），严禁所有人物看起来像同一张脸
- 多人物区分要求：同性别同年龄段的人物必须有至少3处明显不同的外貌特征（如不同发型、不同脸型、不同肤色、不同身高、不同配饰等）

【质量要求】
- 写实摄影风格，细节清晰，纹理丰富，禁止动漫风、油画风、插画风、水彩风
- 光影自然，过渡柔和，避免过度后期感，禁止彩色霓虹光效
- 色彩饱和度适中，整体色调统一协调
- 电影质感，故事感强，氛围渲染到位
- 人物面部特征必须与参考形象绝对保持一致：相同脸型、相同五官比例、相同发型、相同肤色，服装、姿势和环境可随剧情变化
- 同一人物在多张图片中必须是同一个人，禁止换脸或改变面部特征
- 多人物场景：确保所有人物都完整出现在画面中，不得遗漏或部分裁剪任何人物"""

    def __init__(
        self,
        db: Session,
        image_client: Optional[ImageClient] = None,
        storage_service: Optional[ImageStorageService] = None,
    ):
        self.db = db
        self.image_client = image_client or ImageClient()
        self.storage_service = storage_service or ImageStorageService()

    def render_round_scene(
        self, *, game_id: int, story_text: str, character_settings: Dict[str, Any],
        player_name: str, player_image_id: Optional[int], week: Optional[int],
        get_player_image_func: Optional[Callable[[int, Optional[int]], tuple[Optional[str], Optional[int]]]],
        speculative: bool = False,
        remember: Optional[Callable[[scene_references.ReferenceSnapshot], None]] = None,
        round_number: Optional[int] = None,
        story_date: Optional[str] = None,
    ) -> RenderedScene:
        """Render without writing a file or making the branch visible."""
        char_info = self._build_char_info(character_settings, player_name)

        # ★ 从故事文本检测情感基调
        detected_mood = style_manager.detect_mood_from_story(story_text)
        logger.info(f"Detected mood from story: {detected_mood.value}")

        # ★ 获取或应用颜色调板（如果已设置游戏调板，则优先使用）
        if game_id in style_manager._game_palettes:
            palette = style_manager.get_game_palette(game_id)
            logger.info(f"Using game palette: {palette.name}")
        else:
            palette = style_manager.get_palette(detected_mood)
            if not speculative:
                style_manager.set_game_palette(game_id, detected_mood)
            logger.info(f"Setting new palette for game: {palette.name}")

        # ★ 应用时序色彩变化（如果有周数信息）
        temporal_hint = ""
        if week is not None and not story_date:
            # 旧版按周推演。日历故事可以在任意季节开局。
            total_weeks = 52
            temporal_palette = style_manager.apply_temporal_progression(game_id, week, total_weeks)
            temporal_hint = temporal_palette.atmosphere
            logger.info(f"Applied temporal progression: week {week}, hint: {temporal_hint[:50]}...")

        with diagnostic_context(game_id=game_id):
            # Step 1: 分析故事选择场景
            scene_desc, illustration_prompt = self.image_client.analyze_story_for_illustration(
                story_text=story_text[:2000],
                character_info=char_info,
            )

            # Step 2: 获取玩家形象图片作为参考
            reference_url = None
            img_id = None
            referenced_image_ids = []
            appearance_anchor = None

            if get_player_image_func:
                reference_url, img_id = get_player_image_func(game_id, player_image_id)
                if img_id:
                    referenced_image_ids.append(img_id)
                    # ★ 获取外貌锚点数据
                    appearance_anchor = self._get_appearance_anchor(img_id)

            # Step 3: 生成场景插画
            # ★ 构建光线描述（基于调板）
            lighting_desc = palette.lighting
            if temporal_hint:
                lighting_desc += f"。{temporal_hint}"

            # ★ 使用锚点构建更详细的角色描述
            if appearance_anchor:
                # 使用锚点数据构建详细的角色外貌描述
                anchor_desc = appearance_anchor.build_prompt_segment(include_outfit=False)
                logger.info(f"Using appearance anchor for scene generation: {anchor_desc[:100]}...")

                # 将锚点描述融入场景提示词 - 使用强一致性语言
                enhanced_illustration = f"""{illustration_prompt}

【人物外貌特征 - 绝对不可改变】
{anchor_desc}

【面部一致性 - 最高优先级】
- 这是同一个IDENTICAL PERSON，面部必须100%一致
- 必须保持：完全相同的脸型轮廓、完全相同的五官比例和位置、完全相同的眼型/鼻型/嘴型、完全相同的发型（包括发际线、刘海方向、发梢形态）、完全相同的肤色和肤质
- 仅允许改变：姿势、角度、表情、服装、所处环境
- 绝对禁止：改变任何面部结构、改变任何五官形状、换脸成另一个人
- 如果场景中有其他人物，该人物必须有独特且与其他人明显不同的面部特征"""
            else:
                enhanced_illustration = illustration_prompt
                logger.warning("No appearance anchor found, using basic character info")

            # ★ 构建时代约束
            wardrobe = scene_wardrobe_guidance(story_date)
            era_constraints = wardrobe + "\n" + _build_image_era_constraints(character_settings, "zh")

            # 只要求当前片段里的人物入镜，不把全天各处见过的人拼在一起。
            story_characters = self._extract_story_characters(
                scene_desc, character_settings, player_name
            )
            refs = None
            if scene_references.uses_h3(self.image_client):
                refs = scene_references.collect(
                    self.db, self.storage_service, game_id, scene_desc, player_name,
                    portrait=(reference_url, img_id if reference_url else None) if get_player_image_func else None,
                    slot=(week, round_number) if week is not None and round_number is not None else None,
                    people=tuple(c["name"] for c in story_characters), remember=remember,
                )
                referenced_image_ids = refs.ids
            character_manifest = self._build_character_manifest(
                story_characters,
                appearance_anchor=appearance_anchor,
                player_name=player_name,
            )
            logger.info(
                f"Scene characters detected: {[c['name'] for c in story_characters]}, "
                f"manifest length={len(character_manifest)}"
            )

            # ★ 使用优化后的模板生成最终提示词
            final_prompt = self.SCENE_PROMPT_TEMPLATE.format(
                era=char_info["era"],
                era_constraints=era_constraints,
                scene_desc=scene_desc,
                character_manifest=character_manifest,
                lighting_desc=lighting_desc,
                illustration_prompt=illustration_prompt if refs is not None else enhanced_illustration,
                color_palette=palette.build_prompt_segment(),
            )

            def scene_prompt() -> str:
                if reference_url:
                    # ★ 使用锚点构建更精确的编辑提示词
                    if appearance_anchor:
                        facial_sig = appearance_anchor.facial_signature or ""
                        return f"""将参考图片中的同一个人物（IDENTICAL PERSON）融入以下新场景：{scene_desc}。

时代背景：{char_info["era"]}
{era_constraints}

【人物清单 - 以下所有人物必须在场景中同时出现】
{character_manifest}
- 要求：以上列出的每一个人物都必须在画面中清晰可见，不得遗漏任何一人

【人物外貌特征 - 绝对不可改变】
{anchor_desc}

【面部比例签名 - 这是识别该人物的关键】
{facial_sig}

场景动作和氛围：{illustration_prompt}

光线要求：{lighting_desc}
色彩调性：{palette.build_prompt_segment()}

【面部一致性 - 最高优先级，绝对不可违反】
- 这是同一个人物（IDENTICAL PERSON），面部特征必须100%保持一致
- 必须保持：完全相同的脸型轮廓、完全相同的五官比例和位置、完全相同的眼型/鼻型/嘴型、完全相同的发型（包括发际线、刘海方向、发梢形态）、完全相同的肤色和肤质
- 仅允许改变：姿势、角度、表情、服装、所处环境
- 绝对禁止：改变任何面部结构、改变任何五官形状、换脸成另一个人
- 如果场景中有其他人物，每个人物必须有明显不同的面部特征（不同脸型、不同五官、不同发型），严禁所有人物看起来像同一张脸
- 多人物区分要求：同性别同年龄段的人物必须有至少3处明显不同的外貌特征
- 人物与新场景的光影要自然融合，投影方向一致
- 色调要与场景整体调性协调"""
                    return f"""将参考图片中的同一个人物（IDENTICAL PERSON）融入以下新场景：{scene_desc}。

时代背景：{char_info["era"]}
{era_constraints}

【人物清单 - 以下所有人物必须在场景中同时出现】
{character_manifest}
- 要求：以上列出的每一个人物都必须在画面中清晰可见，不得遗漏任何一人

场景动作和氛围：{illustration_prompt}
光线要求：{lighting_desc}
色彩调性：{palette.build_prompt_segment()}

【面部一致性 - 最高优先级】
- 这是同一个人物，面部特征必须100%保持一致
- 仅允许改变：姿势、角度、表情、服装、所处环境
- 绝对禁止：改变任何面部结构、换脸成另一个人
- 如果场景中有其他人物，每个人物必须有明显不同的面部特征，严禁所有人物看起来像同一张脸
- 人物与新场景的光影要自然融合，投影方向一致
- 色调要与场景整体调性协调"""

                return final_prompt

            def generate_image(prompt: str, use_reference: bool):
                if refs is not None:
                    params = {"negative_prompt": self.SCENE_EDIT_NEGATIVE_PROMPT} if use_reference else {"prompt_extend": True}
                    return scene_references.draw(
                        self.image_client, refs if use_reference else scene_references.SceneReferences(),
                        prompt, params,
                    )
                if use_reference and reference_url:
                    results = self.image_client.edit_image(
                        reference_image=reference_url,
                        prompt=prompt,
                        size="1664*928",
                        num_images=1,
                        extra_params={"negative_prompt": self.SCENE_EDIT_NEGATIVE_PROMPT},
                    )

                    if not results:
                        raise ImageGenerationError("Failed to generate scene image with reference")
                    return results[0][0], prompt

                return self.image_client.generate_image(
                    prompt=prompt,
                    size="1664*928",
                    extra_params={"prompt_extend": True},
                )

            prompt = final_prompt if refs is not None else scene_prompt()
            use_reference = bool(refs.ordered) if refs is not None else bool(reference_url)
            try:
                try:
                    image_data, used_prompt = generate_image(prompt, use_reference)
                except (ContentInspectionError, ImageProviderError):
                    raise
                except ImageGenerationError:
                    if not (use_reference and appearance_anchor):
                        raise
                    # Preserve the text-only fallback for an ordinary editing failure.
                    use_reference = False
                    prompt = final_prompt
                    image_data, used_prompt = generate_image(prompt, use_reference)
            except ContentInspectionError as e:
                scene_desc, revised_prompt = self.image_client.rewrite_prompt_for_content_safety(
                    original_prompt=prompt,
                    scene_desc=scene_desc,
                    character_info=char_info,
                    api_error_message=e.api_error_message or str(e),
                )
                if not revised_prompt.strip() or revised_prompt.strip() == prompt.strip():
                    raise
                if story_date and wardrobe not in revised_prompt:
                    revised_prompt = f"{wardrobe}\n{revised_prompt}"
                image_data, used_prompt = generate_image(revised_prompt, use_reference)

            return RenderedScene(image_data, scene_desc, used_prompt, referenced_image_ids if use_reference else [])

    def generate_round_scene_image(
        self,
        game_id: int,
        round_number: int,
        story_text: str,
        character_settings: Dict[str, Any],
        player_name: str,
        player_image_id: Optional[int] = None,
        stage: str = "result",
        week: Optional[int] = None,
        get_week_func: Optional[Callable[[], int]] = None,
        get_player_image_func: Optional[Callable[[int, Optional[int]], tuple]] = None,
        story_date: Optional[str] = None,
        day_index: Optional[int] = None,
        source_key: Optional[str] = None,
        guard: Optional[SceneSourceGuard] = None,
    ) -> "SceneImage":
        """
        自动生成每轮场景插画

        Args:
            game_id: 游戏ID
            round_number: 轮次
            story_text: 故事文本
            character_settings: 角色设定
            player_name: 玩家角色名称
            player_image_id: 可选的玩家形象图片ID
            stage: 场景阶段
            week: 周数
            get_week_func: 获取周数的函数
            get_player_image_func: 获取玩家图片的函数

        Returns:
            SceneImage 实例
        """
        from src.database.models import SceneImage

        week_display = f"第{week + 1}周" if week is not None else "未知周"
        logger.info(
            f"生成场景插画: game={game_id}, {week_display}, round {round_number}, stage={stage}"
        )

        if week is None and get_week_func:
            week = get_week_func()

        week = week or 0
        existing = (
            self.db.query(SceneImage)
            .filter(
                SceneImage.game_id == game_id,
                SceneImage.week == week,
                SceneImage.round_number == round_number,
                SceneImage.stage == stage,
            )
            .populate_existing()
            .first()
        )
        exists = bool(
            existing and existing.storage_path and self.storage_service.image_exists(
                str(existing.storage_path),
                str(existing.storage_type) if existing.storage_type else None,
            )
        )
        # Resolve the committed version after both the cache lookup and any remote storage
        # check. Another process can replace the story while either operation is in flight.
        source = scene_source(saved_scene_state(self.db, game_id), week, round_number)
        if guard is not None:
            source = guard(week, round_number, source)
        source.validate(story_text, stage, story_date, day_index, source_key)
        if source.day_index is not None:
            story_date, day_index = source.story_date, source.day_index
        missing_path = None
        if existing and source.includes(existing):
            if exists:
                week_display = f"第{week + 1}周" if week is not None else "未知周"
                logger.info(
                    f"场景插画已存在: {week_display}, round {round_number}, stage={stage}, 跳过"
                )
                return existing
            # Replace only this path, after rendering. A concurrent redraw can repair it first.
            missing_path = str(existing.storage_path)

        diagnostic_phase = "generation"
        try:
            rendered = None
            if (stage == "event" and day_index is not None and story_date
                    and round_number == day_index and week == day_index // 7):
                def current_portrait() -> Optional[int]:
                    if player_image_id is not None:
                        return player_image_id
                    portrait = selected_portrait(self.db, game_id)
                    return int(portrait.image_id) if portrait is not None else None

                rendered = scene_prefetch.take(
                    DailyScene(game_id, day_index, story_date, story_text,
                               character_settings, player_name),
                    current_portrait, lambda snapshot: snapshot.matches(self.db),
                )
            if rendered is None:
                rendered = self.render_round_scene(
                    game_id=game_id, story_text=story_text, character_settings=character_settings,
                    player_name=player_name, player_image_id=player_image_id, week=week,
                    get_player_image_func=get_player_image_func,
                    story_date=story_date, round_number=round_number,
                )
            image_data, scene_desc, used_prompt, referenced_image_ids = rendered

            diagnostic_phase = "storage"
            # Step 4: 保存图片
            # ★ week 从0开始，entity_name 显示时 +1，与前端一致
            display_week = (week + 1) if week is not None else 0
            storage_path, storage_type = self.storage_service.save_image(
                image_data=image_data,
                game_id=game_id,
                image_type="round_scene",
                entity_name=f"{player_name}_week_{display_week}_round_{round_number}",
                week=week,
                round_number=round_number,
                stage=stage,
            )

            diagnostic_phase = "persistence"
            new_scene = SceneImage(
                game_id=game_id,
                week=week,
                round_number=round_number,
                stage=stage,
                source_key=source.key_for(stage),
                scene_description=scene_desc,
                final_prompt=used_prompt,
                storage_path=storage_path,
                storage_type=storage_type,
                referenced_images=referenced_image_ids,
                importance_score="medium",
                story_date=story_date,
                day_index=day_index,
            )
            saved = commit_scene(
                self.db, self.storage_service, new_scene, missing_path=missing_path, guard=guard,
            )
            emit_diagnostic("image_delivery_finished", phase="persistence", outcome="succeeded",
                            game_id=game_id, asset_id=saved.scene_id, persisted=True)
            return saved
        except SceneVersionConflict:
            raise
        except ContentInspectionError as e:
            raise ImageProviderServiceError.from_provider(ImageProviderError(
                code="image_content_rejected",
                category="invalid_request",
                retryable=False,
                public_message="场景插画未通过内容审核，请调整场景描述或更换参考图后再生成。",
            )) from e
        except ImageProviderError as e:
            self.db.rollback()
            raise ImageProviderServiceError.from_provider(e) from e
        except ImageGenerationError as e:
            logger.error(f"Image generation failed: {e}")
            raise ImageServiceError(f"场景插画生成失败: {e}")
        except Exception as e:
            logger.error(f"Unexpected error in generate_round_scene_image: {e}")
            emit_diagnostic("image_delivery_finished", phase=diagnostic_phase,
                            outcome="failed", error=e, game_id=game_id, persisted=False)
            self.db.rollback()
            raise ImageServiceError(f"生成场景插画失败: {e}")

    def generate_opening_illustration(
        self,
        game_id: int,
        story_text: str,
        character_settings: Dict[str, Any],
        player_name: str,
        player_image_id: Optional[int] = None,
        get_player_image_func: Optional[Callable[[int, Optional[int]], tuple]] = None,
    ) -> ImageModel:
        """
        生成开场故事插画

        Args:
            game_id: 游戏ID
            story_text: 开场故事文本
            character_settings: 角色设定
            player_name: 玩家角色名称
            player_image_id: 可选的玩家形象图片ID
            get_player_image_func: 获取玩家图片的函数

        Returns:
            ImageModel 实例
        """
        logger.info(f"Generating opening illustration for game {game_id}")

        char_info = self._build_char_info(character_settings, player_name)

        # ★ 构建时代约束（防止画面出现时代错位元素）
        era_constraints = _opening_constraints(character_settings)

        # 获取参考图片URL
        reference_url = None
        loaded_id = None
        if player_image_id and get_player_image_func:
            reference_url, loaded_id = get_player_image_func(game_id, player_image_id)

        diagnostic_phase = "generation"
        try:
            reference_ids = [player_image_id] if reference_url and player_image_id else []
            if scene_references.uses_h3(self.image_client):
                scene_desc, illustration = self.image_client.analyze_story_for_illustration(story_text, char_info)
                refs = scene_references.collect(
                    self.db, self.storage_service, game_id, scene_desc, player_name,
                    portrait=(reference_url, loaded_id) if reference_url else None,
                )
                reference_ids = refs.ids
                image_data, prompt_used = scene_references.draw(
                    self.image_client, refs, f"开场镜头：{scene_desc}\n{illustration}\n{era_constraints}", {},
                )
            else:
                image_data, prompt_used, scene_desc = self.image_client.generate_opening_illustration(
                    story_text=story_text,
                    character_info=char_info,
                    reference_image_url=reference_url,
                    size="1664*928",
                    era_constraints=era_constraints,
                )

            diagnostic_phase = "storage"
            storage_path, storage_type = self.storage_service.save_image(
                image_data=image_data,
                game_id=game_id,
                image_type="opening_illustration",
                entity_name=f"{player_name}的开场插画",
            )

            image_model = ImageModel(
                game_id=game_id,
                image_type="opening_illustration",
                entity_name=f"{player_name}的开场插画",
                entity_key="opening_illustration",
                prompt_text=prompt_used,
                storage_path=storage_path,
                storage_type=storage_type,
                metadata_json={
                    "scene_description": scene_desc,
                    "character_settings": character_settings,
                    "player_name": player_name,
                    "reference_image_id": player_image_id,
                    **({"reference_image_ids": reference_ids} if scene_references.uses_h3(self.image_client) else {}),
                },
                version=1,
                is_active=True,
                is_primary=True,
            )

            diagnostic_phase = "persistence"
            # A failed replacement must leave the previous cover active.
            self.db.query(ImageModel).filter(
                ImageModel.game_id == game_id,
                ImageModel.image_type == "opening_illustration",
                ImageModel.is_active.is_(True),
            ).update({"is_active": False})
            self.db.add(image_model)
            self.db.commit()
            self.db.refresh(image_model)

            logger.info(f"Opening illustration saved: image_id={image_model.image_id}")
            emit_diagnostic("image_delivery_finished", phase="persistence", outcome="succeeded",
                            game_id=game_id, asset_id=image_model.image_id, persisted=True)
            return image_model

        except ContentInspectionError as e:
            logger.warning(f"Content inspection failed for illustration: {e}")
            raise ImageContentError(str(e), e.original_prompt or "")
        except ImageProviderError as e:
            self.db.rollback()
            raise ImageProviderServiceError.from_provider(e) from e
        except ImageGenerationError as e:
            logger.error(f"Image generation failed: {e}")
            raise ImageServiceError(f"插画生成失败: {e}")
        except Exception as e:
            logger.error(f"Unexpected error in generate_opening_illustration: {e}")
            emit_diagnostic("image_delivery_finished", phase=diagnostic_phase, outcome="failed",
                            error=e, game_id=game_id, persisted=False)
            self.db.rollback()
            raise ImageServiceError(f"生成开场插画失败: {e}")

    def regenerate_opening_illustration(
        self,
        game_id: int,
        story_text: str,
        character_settings: Dict[str, Any],
        player_name: str,
        player_image_id: Optional[int],
        user_prompt: str,
        current_illustration_id: int,
        get_image_data_func: Optional[Callable[[ImageModel], bytes]] = None,
        get_player_image_func: Optional[Callable[[int, Optional[int]], tuple]] = None,
    ) -> ImageModel:
        """
        基于用户输入重新生成开场故事插画

        Args:
            game_id: 游戏ID
            story_text: 开场故事文本
            character_settings: 角色设定
            player_name: 玩家角色名称
            player_image_id: 可选的玩家形象图片ID
            user_prompt: 用户自定义提示词
            current_illustration_id: 当前插画ID
            get_image_data_func: 获取图片数据的函数
            get_player_image_func: 获取玩家图片的函数

        Returns:
            ImageModel 实例
        """
        logger.info(f"Regenerating opening illustration for game {game_id}")

        active = self.db.query(ImageModel).filter(
            ImageModel.game_id == game_id,
            ImageModel.image_type == "opening_illustration",
            ImageModel.is_active.is_(True),
        )
        selected = active.filter(ImageModel.image_id == current_illustration_id)
        # Keep the stored timestamp spelling, including SQLite dates without microseconds.
        stamp = cast(ImageModel.created_at, String)
        found = selected.add_columns(stamp).populate_existing().first()
        current_illustration: Optional[ImageModel] = found[0] if found else None
        if current_illustration is None and active.first() is not None:
            raise ValueError("开场插画已变更，请刷新后重试")

        # Read the displayed image before replacing its row or removing its file.
        previous = StoredImage.capture(current_illustration) if current_illustration else None
        if current_illustration is not None and found is not None:
            # Bind before rendering. SQLite can reuse a deleted image ID.
            selected = selected.filter(
                ImageModel.entity_key == current_illustration.entity_key,
                ImageModel.entity_name == current_illustration.entity_name,
                ImageModel.storage_path == current_illustration.storage_path,
                ImageModel.storage_type == current_illustration.storage_type,
                ImageModel.version == current_illustration.version,
                stamp == found[1],
            )
        metadata = (current_illustration.metadata_json or {}) if current_illustration else {}
        scene_desc = str(metadata.get("scene_description") or "") if isinstance(metadata, dict) else ""
        reference_url = None
        if current_illustration and get_image_data_func:
            try:
                image_data = get_image_data_func(current_illustration)
                ext = current_illustration.storage_path.rsplit(".", 1)[-1].lower()
                mime_type = "image/png" if ext == "png" else "image/jpeg"
                base64_data = base64.b64encode(image_data).decode("utf-8")
                reference_url = f"data:{mime_type};base64,{base64_data}"
                logger.info(
                    f"Using current illustration as reference (base64, {len(image_data)} bytes)"
                )
            except Exception as e:
                logger.warning(f"Failed to get current illustration: {e}")

        has_scene_reference = bool(reference_url)
        portrait = None
        if player_image_id and get_player_image_func and (not reference_url or scene_references.uses_h3(self.image_client)):
            portrait = get_player_image_func(game_id, player_image_id)
            reference_url = reference_url or portrait[0]

        try:
            if not scene_desc.strip():
                scene_desc, _ = self.image_client.analyze_story_for_illustration(
                    story_text, self._build_char_info(character_settings, player_name)
                )

            combined_prompt = scene_redraw_prompt(
                scene_desc, user_prompt, _opening_date(character_settings),
                has_scene_reference=has_scene_reference,
            ) + "\n" + _build_image_era_constraints(character_settings, "zh")

            reference_ids = [player_image_id] if portrait and portrait[0] and player_image_id else []
            if scene_references.uses_h3(self.image_client):
                refs = scene_references.collect(
                    self.db, self.storage_service, game_id, scene_desc, player_name,
                    portrait=portrait, base=reference_url if has_scene_reference else None,
                )
                reference_ids = refs.ids
                image_data, prompt_used = scene_references.draw(
                    self.image_client, refs, combined_prompt, {"prompt_optimizer": False},
                )
            elif reference_url:
                results = self.image_client.edit_image(
                    reference_image=reference_url,
                    prompt=combined_prompt,
                    size="1664*928",
                    num_images=1,
                    extra_params={
                        "negative_prompt": self.SCENE_EDIT_NEGATIVE_PROMPT,
                        "prompt_optimizer": False,
                    },
                )

                if results:
                    image_data, _ = results[0]
                    prompt_used = combined_prompt
                else:
                    raise ImageGenerationError("Failed to regenerate illustration")
            else:
                image_data, prompt_used = self.image_client.generate_image(
                    prompt=combined_prompt,
                    size="1664*928",
                    extra_params={"prompt_optimizer": False},
                )

            storage_path, storage_type = self.storage_service.save_image(
                image_data=image_data,
                game_id=game_id,
                image_type="opening_illustration",
                entity_name=f"{player_name}的开场插画",
            )

            image_model = ImageModel(
                game_id=game_id,
                image_type="opening_illustration",
                entity_name=f"{player_name}的开场插画",
                entity_key="opening_illustration",
                prompt_text=prompt_used,
                storage_path=storage_path,
                storage_type=storage_type,
                metadata_json={
                    "scene_description": scene_desc,
                    "character_settings": character_settings,
                    "player_name": player_name,
                    "reference_image_id": player_image_id,
                    **({"reference_image_ids": reference_ids} if scene_references.uses_h3(self.image_client) else {}),
                    "user_prompt": user_prompt,
                    "regenerated_from": current_illustration_id,
                },
                version=1,
                is_active=True,
                is_primary=True,
            )

            old_file = (previous.storage_path, previous.storage_type) if previous else None
            if previous:
                superseded = selected.update({"is_active": False}, synchronize_session=False) != 1
            else:
                superseded = active.first() is not None
            if superseded:
                self.db.rollback()
                # A concurrent winner may already point to this file.
                if old_file != (storage_path, storage_type):
                    delete_unreferenced_file(self.db, self.storage_service, storage_path, storage_type)
                raise ImageWriteConflict()
            self.db.add(image_model)
            self.db.commit()
            self.db.refresh(image_model)

            if previous and old_file != (storage_path, storage_type):
                delete_unreferenced_file(
                    self.db, self.storage_service, previous.storage_path, previous.storage_type,
                    retired=previous,
                )
            logger.info(f"Opening illustration regenerated: image_id={image_model.image_id}")
            return image_model

        except ImageWriteConflict:
            raise
        except ContentInspectionError as e:
            logger.warning(f"Content inspection failed for illustration: {e}")
            raise ImageContentError(str(e), e.original_prompt or "")
        except ImageProviderError as e:
            self.db.rollback()
            raise ImageProviderServiceError.from_provider(e) from e
        except ImageGenerationError as e:
            logger.error(f"Image generation failed: {e}")
            raise ImageServiceError(f"插画重新生成失败: {e}")
        except Exception as e:
            logger.error(f"Unexpected error in regenerate_opening_illustration: {e}")
            self.db.rollback()
            raise ImageServiceError(f"重新生成开场插画失败: {e}")

    def _extract_story_characters(
        self,
        story_text: str,
        character_settings: Dict[str, Any],
        player_name: str,
    ) -> List[Dict[str, str]]:
        """从故事文本中提取出现的所有角色（包括玩家和NPC）。

        从 character_settings 的 relationships.key_people 和 family.family_members
        中提取角色，并检查哪些在 story_text 中被提及。

        Returns:
            角色列表，每个角色包含 name 和 description
        """
        characters: List[Dict[str, str]] = []

        # 1. 添加玩家角色
        player_desc = self._build_character_desc_from_settings(character_settings, player_name)
        characters.append({"name": player_name, "description": player_desc})

        # 2. 从 relationships.key_people 提取
        relationships = character_settings.get("relationships", {})
        key_people = relationships.get("key_people", []) if isinstance(relationships, dict) else []
        for person in key_people:
            name = person.get("name", "")
            if name and name != player_name and name in story_text:
                desc = self._build_character_desc(person)
                characters.append({"name": name, "description": desc})

        # 3. 从 family.family_members 提取
        family = character_settings.get("family", {})
        family_members = family.get("family_members", []) if isinstance(family, dict) else []
        for member in family_members:
            name = member.get("name", "")
            if (
                name
                and name != player_name
                and name not in [c["name"] for c in characters]
                and name in story_text
            ):
                desc = self._build_character_desc(member)
                characters.append({"name": name, "description": desc})

        return characters

    @staticmethod
    def _build_character_desc(person: Dict[str, Any]) -> str:
        """从人物数据构建简短描述."""
        parts = []
        if person.get("relationship"):
            parts.append(str(person["relationship"]))
        if person.get("age"):
            parts.append(f"{person['age']}岁")
        if person.get("gender"):
            parts.append(str(person["gender"]))
        if person.get("occupation"):
            parts.append(str(person["occupation"]))
        if person.get("appearance"):
            parts.append(str(person["appearance"]))
        if person.get("personality"):
            parts.append(str(person["personality"]))
        return "，".join(parts) if parts else "一个普通人"

    @staticmethod
    def _build_character_desc_from_settings(character_settings: Dict[str, Any], name: str) -> str:
        """从 character_settings 构建玩家角色描述."""
        parts = []
        age = character_settings.get("age")
        if age:
            if isinstance(age, dict):
                age_val = age.get("age", "")
                if age_val:
                    parts.append(f"{age_val}岁")
            elif isinstance(age, (int, float)):
                parts.append(f"{age}岁")
        gender = character_settings.get("gender")
        if gender:
            if isinstance(gender, dict):
                parts.append(str(gender.get("gender", "")))
            elif isinstance(gender, str):
                parts.append(gender)
        appearance = character_settings.get("appearance")
        if appearance:
            if isinstance(appearance, dict):
                app_parts = []
                for k in ["face", "hair", "eyes", "height", "build", "style"]:
                    v = appearance.get(k)
                    if v:
                        app_parts.append(str(v))
                if app_parts:
                    parts.append("，".join(app_parts))
            elif isinstance(appearance, str):
                parts.append(appearance)
        return "，".join(parts) if parts else name

    def _build_character_manifest(
        self,
        characters: List[Dict[str, str]],
        appearance_anchor: Optional[CharacterAppearanceAnchor] = None,
        player_name: str = "",
    ) -> str:
        """构建人物清单段落，用于注入场景提示词。

        Args:
            characters: 角色列表（来自 _extract_story_characters）
            appearance_anchor: 玩家角色的外貌锚点（如果有）
            player_name: 玩家角色名称

        Returns:
            格式化的人物清单文本
        """
        if not characters:
            return "- 主角在场景中"

        lines = []
        for idx, char in enumerate(characters):
            name = char["name"]
            desc = char["description"]
            position = self._get_character_position_hint(idx, len(characters))

            # 如果是玩家角色且有外貌锚点，使用锚点描述
            if name == player_name and appearance_anchor:
                anchor_desc = appearance_anchor.build_prompt_segment(include_outfit=False)
                lines.append(
                    f"- {name}（{position}）：{desc}。" f"【外貌锚点 - 绝对不可改变】{anchor_desc}"
                )
            else:
                lines.append(f"- {name}（{position}）：{desc}")

        # 添加多人物区分要求
        if len(characters) > 1:
            lines.append(
                "- 【人物区分要求】以上每个人物必须有明显不同的面部特征和外貌，"
                "禁止任何两个人物看起来像同一张脸"
            )

        return "\n".join(lines)

    @staticmethod
    def _get_character_position_hint(index: int, total: int) -> str:
        """根据人物数量和索引返回画面位置提示."""
        if total == 1:
            return "画面中央"
        if total == 2:
            positions = ["画面左侧", "画面右侧"]
            return positions[index % 2]
        if total == 3:
            positions = ["画面左侧", "画面中央", "画面右侧"]
            return positions[index % 3]
        # 4+ 人物
        positions = [
            "画面左侧前景",
            "画面右侧前景",
            "画面左侧背景",
            "画面右侧背景",
            "画面中央",
            "画面中央偏左",
            "画面中央偏右",
        ]
        return positions[index % len(positions)]

    def _build_char_info(
        self, character_settings: Dict[str, Any], player_name: str
    ) -> Dict[str, Any]:
        """构建角色信息字典"""
        char_info = {"name": player_name, "era": scene_era_label(character_settings)[:30] or "现代"}

        # 提取性别
        gender = character_settings.get("gender")
        if gender:
            if isinstance(gender, dict):
                char_info["gender"] = gender.get("gender", "")
            elif isinstance(gender, str):
                char_info["gender"] = gender

        # 提取年龄
        age = character_settings.get("age")
        if age:
            if isinstance(age, dict):
                char_info["age"] = age.get("age", "")
            elif isinstance(age, (int, float)):
                char_info["age"] = str(age)

        return char_info

    def _get_appearance_anchor(self, image_id: int) -> Optional[CharacterAppearanceAnchor]:
        """从人物图片记录中获取外貌锚点.

        Args:
            image_id: 人物图片ID

        Returns:
            CharacterAppearanceAnchor 实例，如果不存在则返回 None
        """
        try:
            image = self.db.query(ImageModel).filter(ImageModel.image_id == image_id).first()
            if not image or not image.metadata_json:
                return None

            anchor_data = image.metadata_json.get("appearance_anchor")
            if not anchor_data:
                return None

            return CharacterAppearanceAnchor.from_dict(anchor_data)
        except Exception as e:
            logger.warning(f"Failed to get appearance anchor for image {image_id}: {e}")
            return None
