"""SQLite database models."""

import json
from contextlib import contextmanager
from datetime import datetime
from uuid import uuid4
from typing import Any, Callable, Generator, Optional, TypeVar, cast

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
    create_engine,
    event,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Connection
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, Session, relationship, sessionmaker

from config.settings import settings

VOICE_ASSET_VERSION = 3


class Base(DeclarativeBase):
    pass


F = TypeVar("F", bound=Callable[..., Any])


class User(Base):
    """用户模型 - 支持通过私有ID登录，公有ID加好友"""

    __tablename__ = "users"

    user_id = Column(Integer, primary_key=True, autoincrement=True)
    private_id = Column(String(32), unique=True, nullable=False, index=True)  # 登录用
    public_id = Column(
        String(8), unique=True, nullable=False, index=True
    )  # 显示/加好友用
    display_name = Column(String(50), nullable=True)  # 可选昵称
    created_at = Column(DateTime, default=datetime.utcnow)
    last_login = Column(DateTime, nullable=True)

    # ★ 服务端会话管理：记录最近活跃的游戏ID，用于自动恢复
    last_active_game_id = Column(
        Integer, ForeignKey("games.game_id"), nullable=True, index=True
    )

    # 关联
    # 明确指定 foreign_keys，因为 users-games 之间存在两个外键路径
    games = relationship(
        "Game",
        foreign_keys="Game.user_id",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    # 我发起的好友请求
    sent_friend_requests = relationship(
        "Friendship",
        foreign_keys="Friendship.user_id",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    # 我收到的好友请求
    received_friend_requests = relationship(
        "Friendship",
        foreign_keys="Friendship.friend_id",
        back_populates="friend",
        cascade="all, delete-orphan",
    )


class MembershipPass(Base):
    """One verified payment or trial invitation. Codes and payment references stay off disk."""

    __tablename__ = "membership_passes"
    pass_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), index=True)
    plan: Mapped[str] = mapped_column(String(12))
    price_fen: Mapped[int]
    chapters: Mapped[int]
    days: Mapped[Optional[int]]
    receipt_digest: Mapped[Optional[str]] = mapped_column(String(64), unique=True)
    code_digest: Mapped[str] = mapped_column(String(64), unique=True)
    issued_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    redeemed_at: Mapped[Optional[datetime]]
    expires_at: Mapped[Optional[datetime]]
    revoked_at: Mapped[Optional[datetime]]


class MembershipDebit(Base):
    """A saved chapter stays spent across game deletion, pruning, and rewinds."""

    __tablename__ = "membership_debits"
    # Deliberately no FK to games. Deleting a story cannot refund its chapters.
    game_id: Mapped[int] = mapped_column(primary_key=True)
    chapter_key: Mapped[str] = mapped_column(String(100), primary_key=True)
    pass_id: Mapped[int] = mapped_column(ForeignKey("membership_passes.pass_id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


class Friendship(Base):
    """好友关系模型"""

    __tablename__ = "friendships"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)  # 发起者
    friend_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)  # 接收者
    status = Column(String(20), default="pending")  # pending/accepted/rejected
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 关联
    user = relationship(
        "User", foreign_keys=[user_id], back_populates="sent_friend_requests"
    )
    friend = relationship(
        "User", foreign_keys=[friend_id], back_populates="received_friend_requests"
    )

    # 确保同一对用户之间只有一条好友记录
    __table_args__ = (Index("ix_friendship_pair", "user_id", "friend_id", unique=True),)


class Game(Base):
    """Game session model."""

    __tablename__ = "games"

    game_id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        Integer, ForeignKey("users.user_id"), nullable=True, index=True
    )  # 关联用户
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, index=True
    )  # 最后修改时间，H-08: 添加索引
    language = Column(String(10), default="en")
    initial_state = Column(JSON)
    final_state = Column(JSON, nullable=True)
    ending_type = Column(String(50), nullable=True)
    ending_summary = Column(Text, nullable=True)
    is_public = Column(Boolean, default=False)  # 是否公开给好友查看
    narrative_style_id = Column(String, nullable=True)  # 叙事风格ID
    constraint_level = Column(
        String, default="expert"
    )  # 叙事质量级别: fast/expert/master

    # Relationships
    user = relationship("User", back_populates="games", foreign_keys=[user_id])
    states = relationship(
        "GameState", back_populates="game", cascade="all, delete-orphan"
    )
    life_summaries = relationship("LifeSummaryMemo", cascade="all, delete-orphan")
    regeneration_receipts = relationship(
        "RegenerationReceipt", cascade="all, delete-orphan"
    )
    decisions = relationship(
        "Decision", back_populates="game", cascade="all, delete-orphan"
    )
    ending = relationship(
        "Ending", back_populates="game", cascade="all, delete-orphan", uselist=False
    )
    collection_image_jobs = relationship("CollectionImageJob", cascade="all, delete-orphan")
    story_archive = relationship("StoryArchive", uselist=False, cascade="all, delete-orphan")
    import_receipt = relationship("StoryImportJob", uselist=False, cascade="all, delete-orphan")
    images = relationship("Image", back_populates="game", cascade="all, delete-orphan")
    scene_images = relationship(
        "SceneImage", back_populates="game", cascade="all, delete-orphan"
    )
    playlist = relationship(
        "GamePlaylist",
        back_populates="game",
        uselist=False,
        cascade="all, delete-orphan",
    )
    story_cast = relationship("StoryCast", uselist=False, cascade="all, delete-orphan")
    story_publication = relationship(
        "StoryPublication", back_populates="game", uselist=False, cascade="all, delete-orphan"
    )

    # ★ 复合索引：加速 list_saved_games 查询 (user_id + ending_type IS NULL + ORDER BY updated_at)
    __table_args__ = (
        Index("ix_games_user_ending_updated", "user_id", "ending_type", "updated_at"),
    )


class StoryImportJob(Base):
    """Private staging area. Only the idempotency receipt survives publication."""

    __tablename__ = "story_import_jobs"

    job_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id", ondelete="CASCADE"), index=True)
    active_user: Mapped[Optional[int]] = mapped_column(Integer, unique=True)
    request_digest: Mapped[str] = mapped_column(String(64))
    pdf: Mapped[bool] = mapped_column(Boolean)
    source: Mapped[Optional[bytes]] = mapped_column(LargeBinary, deferred=True)
    checkpoint: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON(none_as_null=True), deferred=True)
    status: Mapped[str] = mapped_column(String(20))
    message: Mapped[str] = mapped_column(Text, default="")
    retryable: Mapped[bool] = mapped_column(Boolean, default=False)
    lease: Mapped[Optional[str]] = mapped_column(String(32))
    game_id: Mapped[Optional[int]] = mapped_column(ForeignKey("games.game_id", ondelete="CASCADE"), unique=True)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow, onupdate=datetime.utcnow)


class StoryArchive(Base):
    """One private, read-only copy per game, never a player decision or a day."""

    __tablename__ = "story_archives"

    game_id: Mapped[int] = mapped_column(ForeignKey("games.game_id", ondelete="CASCADE"), primary_key=True)
    chapters: Mapped[list[dict[str, str]]] = mapped_column(JSON, deferred=True)
    carry: Mapped[str] = mapped_column(Text, default="")
    artwork: Mapped[list[dict[str, str]]] = mapped_column(JSON)


class LifeSummaryMemo(Base):
    """Validated summaries only. The source text already lives in the save."""

    __tablename__ = "life_summary_memos"

    game_id: Mapped[int] = mapped_column(ForeignKey("games.game_id", ondelete="CASCADE"), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    summary: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


class RegenerationReceipt(Base):
    """Bounded retry fingerprints, separate from rewindable player snapshots."""

    __tablename__ = "regeneration_receipts"
    receipt_id: Mapped[int] = mapped_column(primary_key=True)
    game_id: Mapped[int] = mapped_column(ForeignKey("games.game_id", ondelete="CASCADE"))
    operation_digest: Mapped[str] = mapped_column(String(64))
    result_digest: Mapped[Optional[str]] = mapped_column(String(64))
    pending_until: Mapped[Optional[datetime]] = mapped_column(DateTime)

    __table_args__ = (
        Index("ix_regeneration_game_operation", "game_id", "operation_digest", unique=True),
        # A delayed worker must never acquire a newer row by a reused SQLite id.
        {"sqlite_autoincrement": True},
    )


class GameState(Base):
    """Game state snapshot model."""

    __tablename__ = "game_states"

    state_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False)
    week = Column(Integer, nullable=False)
    age = Column(Integer, nullable=False)
    state_json = Column(JSON, nullable=False)
    # Separate from imported story JSON and omitted from ordinary story reads.
    collection_images: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON(none_as_null=True), deferred=True
    )
    created_at = Column(DateTime, default=datetime.utcnow)

    # ★ 时间回溯存档系统：区分手动存档点和自动快照
    is_save_point = Column(Boolean, default=False)  # 是否为手动存档点
    save_name = Column(String(100), nullable=True)  # 存档名称（可选）

    # Relationships
    game = relationship("Game", back_populates="states")

    # H-08: 复合索引优化查询性能
    __table_args__ = (
        Index("ix_game_state_game_week", "game_id", "week"),
        # ★ 加速 load_saved_game 的 ORDER BY created_at DESC 查询
        Index("ix_game_state_game_created", "game_id", "created_at"),
    )


class StoryPublication(Base):
    """Owner-controlled anonymous plaza visibility, separate from friend sharing."""

    __tablename__ = "story_publications"

    game_id = Column(Integer, ForeignKey("games.game_id"), primary_key=True)
    public_id = Column(String(32), nullable=False, unique=True, index=True)
    enabled = Column(Boolean, nullable=False, default=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    game = relationship("Game", back_populates="story_publication")


class StoryVideoJob(Base):
    """Records a paid submission and its provider task across app restarts."""

    __tablename__ = "story_video_jobs"

    job_id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False)
    # Keep the daily submission record when a player deletes their save.
    game_id = Column(Integer, ForeignKey("games.game_id", ondelete="SET NULL"), nullable=True)
    event_id = Column(String(100), nullable=False)
    revision = Column(Integer, nullable=False)
    story_date = Column(String(10), nullable=False)
    quota_day = Column(String(10), nullable=False)
    status = Column(String(20), nullable=False)
    task_id = Column(String(128), nullable=True)
    file_id = Column(String(128), nullable=True)
    provider_model = Column(String(40), nullable=True)
    playback_url = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    next_check_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_story_video_user_quota", "user_id", "quota_day", unique=True),
        Index("ix_story_video_scene", "game_id", "event_id", "revision", unique=True),
    )


class Decision(Base):
    """Decision record model."""

    __tablename__ = "decisions"

    decision_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False)
    week = Column(Integer, nullable=False)
    event_description = Column(Text, nullable=False)
    choice_text = Column(String(200), nullable=False)
    effects = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    game = relationship("Game", back_populates="decisions")

    # H-08: 复合索引优化查询性能
    __table_args__ = (Index("ix_decision_game_week", "game_id", "week"),)


class Ending(Base):
    """Ending record model."""

    __tablename__ = "endings"

    ending_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, unique=True)
    final_state = Column(JSON, nullable=False)
    ending_type = Column(String(50), nullable=False)
    summary = Column(Text, nullable=False)
    achievements = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    game = relationship("Game", back_populates="ending", uselist=False)


class CharacterPreset(Base):
    """Character preset model for saving character creation settings."""

    __tablename__ = "character_presets"

    preset_id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        Integer, ForeignKey("users.user_id"), nullable=True, index=True
    )  # 关联用户，可为空（兼容旧数据）
    preset_name = Column(String(100), nullable=False)
    player_name = Column(String(100), nullable=False)
    life_vision = Column(Text, nullable=True)
    character_settings = Column(JSON, nullable=False)
    narrative_style_id = Column(String, default="chinese_classic_saga")  # 叙事风格ID
    constraint_level = Column(
        String, default="expert"
    )  # 叙事质量级别: fast/expert/master
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 关联
    user = relationship("User", backref="character_presets")


class Image(Base):
    """Image model - 存储所有生成的图片（人物/地点/物品）"""

    __tablename__ = "images"

    image_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, index=True)

    # 图片类型: character(人物) | location(地点) | item(物品)
    image_type = Column(String(20), nullable=False, index=True)

    # 实体标识（用于关联）
    entity_name = Column(String(100), nullable=False)  # 人物名/地点名/物品名
    entity_key = Column(
        String(100), nullable=True
    )  # 唯一标识键（如 player_main, npc_1 等）

    # 图片信息
    prompt_text = Column(Text, nullable=False)  # 生成时使用的prompt
    storage_path = Column(String(500), nullable=False)  # 存储路径
    storage_type = Column(String(20), default="local")  # local | oss

    # 元数据
    metadata_json = Column(JSON, nullable=True)  # 额外信息(JSON)

    # 版本控制（支持重新生成）
    version = Column(Integer, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=True)  # 是否为当前版本

    # 主图/变体关系
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=True)  # 是否为主图（第一张）
    primary_image_id = Column(
        Integer, ForeignKey("images.image_id"), nullable=True
    )  # 关联的主图ID

    created_at = Column(DateTime, default=datetime.utcnow)

    # 关联
    game = relationship("Game", back_populates="images")

    # 索引
    __table_args__ = (
        Index("ix_images_game_type_entity", "game_id", "image_type", "entity_name"),
        Index("idx_image_lookup", "game_id", "image_type", "entity_name", "is_active"),
    )


class CollectionImageJob(Base):
    """One collection image operation. Provider input stays out of the receipt."""

    __tablename__ = "collection_image_jobs"

    job_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    game_id: Mapped[int] = mapped_column(ForeignKey("games.game_id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(Integer)
    entity_type: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(Text)
    redraw: Mapped[bool] = mapped_column(Boolean)
    request_digest: Mapped[str] = mapped_column(String(64))
    active_key: Mapped[Optional[str]] = mapped_column(Text, unique=True)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    image_id: Mapped[Optional[int]] = mapped_column(Integer)
    result_fingerprint: Mapped[Optional[str]] = mapped_column(String(64))
    source_scope: Mapped[Optional[str]] = mapped_column(Text)
    error_code: Mapped[Optional[str]] = mapped_column(String(80))
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow, onupdate=datetime.utcnow)


class PortraitImageGenerationJob(Base):
    """Durable background job for a game's main-character portrait."""

    __tablename__ = "portrait_image_generation_jobs"

    job_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, index=True)
    entity_key = Column(String(100), nullable=False, default="player_main")
    request_json = Column(JSON, nullable=False)
    image_id = Column(Integer, ForeignKey("images.image_id"), nullable=True)
    status = Column(String(20), nullable=False, index=True, default="queued")
    attempt_count = Column(Integer, nullable=False, default=0)
    error_code = Column(String(80), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    game = relationship("Game")
    user = relationship("User")
    image = relationship("Image")

    __table_args__ = (
        Index(
            "ix_portrait_image_jobs_active_lookup",
            "game_id",
            "user_id",
            "entity_key",
            "status",
            "created_at",
        ),
    )


class PortraitCandidateBatch(Base):
    """A durable set of protagonist portrait candidates."""

    __tablename__ = "portrait_candidate_batches"

    batch_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    job_id = Column(
        Integer, ForeignKey("portrait_image_generation_jobs.job_id"), nullable=False, unique=True
    )
    origin_revision = Column(Integer, nullable=True)
    mode = Column(String(20), nullable=False)
    active_key = Column(String(160), nullable=True, unique=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class PortraitCandidateSlot(Base):
    """One independently generated candidate in a batch."""

    __tablename__ = "portrait_candidate_slots"

    batch_id = Column(
        Integer, ForeignKey("portrait_candidate_batches.batch_id"), primary_key=True
    )
    slot_index = Column(Integer, primary_key=True)
    image_id = Column(Integer, ForeignKey("images.image_id"), nullable=True)
    status = Column(String(20), nullable=False, default="queued")
    error_code = Column(String(80), nullable=True)


class PortraitSelection(Base):
    """The portrait currently chosen for a game."""

    __tablename__ = "portrait_selections"

    game_id = Column(Integer, ForeignKey("games.game_id"), primary_key=True)
    image_id = Column(Integer, ForeignKey("images.image_id"), nullable=False)
    is_user_selected = Column(Boolean, nullable=False, default=False)


class SceneImage(Base):
    """Scene image model - 场景插图"""

    __tablename__ = "scene_images"

    scene_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, index=True)
    week = Column(Integer, nullable=False, default=0)  # ★ 新增：周数
    round_number = Column(Integer, nullable=False)  # 对应游戏轮次
    story_date = Column(String(10), nullable=True, index=True)
    day_index = Column(Integer, nullable=True, index=True)
    source_key = Column(String(64), nullable=True)
    stage = Column(String(20), default="result")  # ★ event(事件故事) | result(结果故事)

    # 场景信息
    scene_description = Column(Text, nullable=False)  # 场景描述
    final_prompt = Column(Text, nullable=False)  # 最终生成的prompt

    # 生成的场景图片
    storage_path = Column(String(500), nullable=False)
    storage_type = Column(String(20), default="local")  # local | oss

    # 关联的实体图片ID列表
    referenced_images = Column(JSON, nullable=True)  # [image_id1, image_id2, ...]

    # 元数据
    importance_score = Column(String(10), nullable=True)  # 重要性评分

    created_at = Column(DateTime, default=datetime.utcnow)

    # 关联
    game = relationship("Game", back_populates="scene_images")

    # 索引 - 包含 week 的唯一复合索引，防止并发时重复写入同一场景
    __table_args__ = (
        Index(
            "ix_scene_images_game_week_round_stage",
            "game_id",
            "week",
            "round_number",
            "stage",
            unique=True,
        ),
        Index(
            "ix_scene_images_game_day_stage",
            "game_id",
            "day_index",
            "stage",
            unique=True,
        ),
    )


class GamePlaylist(Base):
    """Per-game persistent music playlist.

    Stores the current song, upcoming queue, and playback state
    so music survives page navigation and game progression.
    """

    __tablename__ = "game_playlists"

    playlist_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(
        Integer, ForeignKey("games.game_id"), nullable=False, unique=True, index=True
    )

    # Playback state
    current_song_json = Column(JSON, nullable=True)
    queue_json = Column(JSON, default=list)
    played_songs_json = Column(JSON, default=list)
    is_playing = Column(Boolean, default=False)
    volume = Column(Float, default=0.5)
    current_position_ms = Column(Integer, default=0)

    # Recommendation metadata
    recommendation_mood = Column(String(50), nullable=True)
    recommendation_keywords = Column(JSON, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    game = relationship("Game", back_populates="playlist")


class StoryCast(Base):
    """Optimistic version protects assignments against concurrent chapter requests."""

    __tablename__ = "story_casts"
    game_id: Mapped[int] = mapped_column(Integer, ForeignKey("games.game_id", ondelete="CASCADE"), primary_key=True)
    scope: Mapped[str] = mapped_column(String(32), nullable=False, default=lambda: uuid4().hex)
    design_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    dialogue: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    actors: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    __mapper_args__ = {"version_id_col": version}


class VoiceReadingSetting(Base):
    """Persisted per-user voice reading settings."""

    __tablename__ = "voice_reading_settings"

    setting_id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        Integer, ForeignKey("users.user_id"), nullable=False, unique=True, index=True
    )
    selected_voice_color = Column(String(80), nullable=True)
    auto_read_enabled = Column(Boolean, default=True, nullable=False)
    selected_speed = Column(Float, default=1.0, nullable=False)
    speech_controls = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User")


class GeneratedVoiceAsset(Base):
    """Persisted metadata for reusable generated story narration audio."""

    __tablename__ = "generated_voice_assets"

    asset_id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, index=True)
    source_type = Column(String(40), nullable=False, index=True)
    context_json = Column(JSON, nullable=False)
    text_hash = Column(String(128), nullable=False, index=True)
    voice_id = Column(String(80), nullable=False, index=True)
    speed = Column(Float, default=1.0, nullable=False)
    provider = Column(String(80), nullable=False, index=True)
    model = Column(String(120), nullable=False)
    storage_path = Column(String(500), nullable=False)
    duration_ms = Column(Integer, nullable=False)
    asset_version = Column(Integer, default=VOICE_ASSET_VERSION, nullable=False)
    status = Column(String(30), nullable=False, index=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User")

    __table_args__ = (
        Index(
            "ix_generated_voice_asset_hash_voice_speed",
            "text_hash",
            "voice_id",
            "speed",
            "status",
        ),
    )


class VoiceReadingJob(Base):
    """Story narration job state recoverable after reload."""

    __tablename__ = "voice_reading_jobs"

    job_id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, index=True)
    dedupe_key = Column(String(128), nullable=True, unique=True, index=True)
    asset_id = Column(
        Integer, ForeignKey("generated_voice_assets.asset_id"), nullable=True
    )
    context_json = Column(JSON, nullable=False)
    text_hash = Column(String(128), nullable=False, index=True)
    voice_id = Column(String(80), nullable=False)
    speed = Column(Float, default=1.0, nullable=False)
    asset_version = Column(Integer, default=VOICE_ASSET_VERSION, nullable=False)
    status = Column(String(30), nullable=False, index=True)
    error_code = Column(String(80), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User")
    asset = relationship("GeneratedVoiceAsset")
    segments = relationship(
        "VoiceReadingSegment",
        back_populates="job",
        cascade="all, delete-orphan",
        order_by="VoiceReadingSegment.paragraph_index",
    )


class VoiceReadingSegment(Base):
    """One ordered paragraph in a chapter narration job."""

    __tablename__ = "voice_reading_segments"

    segment_id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(
        Integer, ForeignKey("voice_reading_jobs.job_id"), nullable=False, index=True
    )
    asset_id = Column(
        Integer, ForeignKey("generated_voice_assets.asset_id"), nullable=True
    )
    paragraph_index = Column(Integer, nullable=False)
    text_hash = Column(String(128), nullable=False, index=True)
    text_content = Column(Text, nullable=False)
    start_ms = Column(Integer, nullable=True)
    end_ms = Column(Integer, nullable=True)
    status = Column(String(30), nullable=False, default="queued", index=True)
    error_code = Column(String(80), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    job = relationship("VoiceReadingJob", back_populates="segments")
    asset = relationship("GeneratedVoiceAsset")

    __table_args__ = (
        Index(
            "ix_voice_segment_job_paragraph",
            "job_id",
            "paragraph_index",
            unique=True,
        ),
    )


class VoiceReadingProgress(Base):
    """Per-story listening position owned by one user."""

    __tablename__ = "voice_reading_progress"

    progress_id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, index=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, index=True)
    day_index = Column(Integer, nullable=False)
    story_date = Column(String(10), nullable=True)
    text_hash = Column(String(128), nullable=False)
    voice_id = Column(String(80), nullable=False)
    speed = Column(Float, nullable=False, default=1.0)
    paragraph_index = Column(Integer, nullable=False, default=0)
    position_ms = Column(Integer, nullable=False, default=0)
    completed = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    user = relationship("User")
    game = relationship("Game")

    __table_args__ = (
        Index(
            "ix_voice_progress_story_identity",
            "user_id",
            "game_id",
            "day_index",
            "text_hash",
            "voice_id",
            "speed",
            unique=True,
        ),
    )


class DailyRecommendedPrefetch(Base):
    """Persisted speculative next-day event for one recommended choice."""

    __tablename__ = "daily_recommended_prefetches"

    prefetch_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True, index=True)
    event_id = Column(String(96), nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    day_index = Column(Integer, nullable=False)
    option_index = Column(Integer, nullable=False)
    state_fingerprint = Column(String(128), nullable=False)
    status = Column(String(30), nullable=False, default="queued", index=True)
    next_event_json = Column(JSON, nullable=True)
    tts_job_id = Column(Integer, ForeignKey("voice_reading_jobs.job_id"), nullable=True)
    voice_id = Column(String(80), nullable=True)
    voice_speed = Column(Float, nullable=True)
    demanded = Column(Boolean, nullable=False, default=False)
    lease_token = Column(String(64), nullable=True, index=True)
    lease_expires_at = Column(DateTime, nullable=True)
    error_code = Column(String(80), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )
    consumed_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index(
            "ix_daily_recommended_prefetch_identity",
            "game_id",
            "event_id",
            "revision",
            "option_index",
            "state_fingerprint",
            unique=True,
        ),
    )


class DailyWorldProjection(Base):
    """One revision-fenced world projection for an accepted daily event."""

    __tablename__ = "daily_world_projections"

    projection_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, index=True)
    event_id = Column(String(96), nullable=False)
    revision = Column(Integer, nullable=False)
    day_index = Column(Integer, nullable=False, index=True)
    story_date = Column(String(10), nullable=True)
    source_hash = Column(String(128), nullable=False)
    status = Column(String(32), nullable=False, default="pending", index=True)
    story_patch_json = Column(JSON, nullable=True)
    option_patches_json = Column(JSON, nullable=True)
    coverage_json = Column(JSON, nullable=True)
    attempt_count = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=False, index=True)
    lease_owner = Column(String(96), nullable=True, index=True)
    lease_expires_at = Column(DateTime, nullable=True)
    error_code = Column(String(80), nullable=True)
    repair_audit_id = Column(
        Integer,
        ForeignKey("daily_world_projection_repair_audits.audit_id"),
        nullable=True,
    )
    repair_selected_option_index = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow
    )
    applied_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index(
            "ix_daily_world_projection_identity",
            "game_id",
            "event_id",
            "revision",
            unique=True,
        ),
        Index(
            "ix_daily_world_projection_due",
            "status",
            "next_attempt_at",
            "lease_expires_at",
        ),
        Index(
            "ix_daily_world_projections_repair_audit_id_runtime",
            "repair_audit_id",
        ),
    )


class DailyWorldProjectionAttempt(Base):
    """Per-provider-call accounting for a daily world projection."""

    __tablename__ = "daily_world_projection_attempts"

    attempt_id = Column(Integer, primary_key=True, autoincrement=True)
    projection_id = Column(
        Integer,
        ForeignKey("daily_world_projections.projection_id"),
        nullable=False,
        index=True,
    )
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, index=True)
    started_at = Column(DateTime, nullable=False, index=True)
    finished_at = Column(DateTime, nullable=True)
    outcome = Column(String(32), nullable=False, default="running", index=True)
    error_code = Column(String(80), nullable=True, index=True)


class DailyWorldProjectionRepairAudit(Base):
    """Durable operator audit trail for a projection-only save repair."""

    __tablename__ = "daily_world_projection_repair_audits"

    audit_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, index=True)
    state_id = Column(Integer, nullable=False)
    report_hash = Column(String(64), nullable=False, index=True)
    backup_path = Column(String(700), nullable=False)
    backup_sha256 = Column(String(64), nullable=False)
    non_projection_digest_before = Column(String(64), nullable=False)
    non_projection_digest_after = Column(String(64), nullable=True)
    status = Column(String(32), nullable=False, index=True)
    detail_json = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)


class GeneratedMusicAsset(Base):
    """Persisted metadata for reusable AI-generated background music."""

    __tablename__ = "generated_music_assets"

    asset_id = Column(Integer, primary_key=True, autoincrement=True)
    game_id = Column(Integer, ForeignKey("games.game_id"), nullable=False, index=True)
    source = Column(String(30), default="ai_generated", nullable=False)
    provider = Column(String(80), nullable=False, index=True)
    model = Column(String(120), nullable=False)
    status = Column(String(30), nullable=False, index=True)
    music_brief_json = Column(JSON, nullable=False)
    prompt_text = Column(Text, nullable=False)
    brief_hash = Column(String(128), nullable=False, index=True)
    storage_path = Column(String(500), nullable=False)
    duration_ms = Column(Integer, nullable=False)
    loopable = Column(Boolean, default=True, nullable=False)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    game = relationship("Game")
    library_entry = relationship(
        "GeneratedMusicLibraryEntry",
        back_populates="asset",
        cascade="all, delete-orphan",
        uselist=False,
    )

    __table_args__ = (
        Index(
            "ix_generated_music_asset_brief_provider",
            "brief_hash",
            "provider",
        ),
    )


class GeneratedMusicLibraryEntry(Base):
    """Sanitized searchable profile for a ready AI-generated music asset."""

    __tablename__ = "generated_music_library_entries"

    entry_id = Column(Integer, primary_key=True, autoincrement=True)
    asset_id = Column(
        Integer,
        ForeignKey("generated_music_assets.asset_id"),
        nullable=False,
        unique=True,
        index=True,
    )
    source_game_id = Column(
        Integer, ForeignKey("games.game_id"), nullable=False, index=True
    )
    provider = Column(String(80), nullable=False, index=True)
    model = Column(String(120), nullable=False, index=True)
    status = Column(String(30), nullable=False, index=True)
    mood = Column(String(120), nullable=False, index=True)
    scene_type = Column(String(160), nullable=False, index=True)
    environment = Column(String(240), nullable=False, index=True)
    pacing = Column(String(80), nullable=False)
    energy = Column(String(80), nullable=False, index=True)
    instruments_json = Column(JSON, nullable=False)
    negative_cues_json = Column(JSON, nullable=False)
    generation_settings_json = Column(JSON, nullable=False)
    prompt_fingerprint = Column(String(128), nullable=False, index=True)
    duration_ms = Column(Integer, nullable=False)
    loopable = Column(Boolean, default=True, nullable=False, index=True)
    usage_count = Column(Integer, default=0, nullable=False)
    last_used_at = Column(DateTime, nullable=True)
    last_used_game_id = Column(
        Integer, ForeignKey("games.game_id"), nullable=True, index=True
    )
    last_match_score = Column(Integer, nullable=True)
    last_match_reason = Column(String(120), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    asset = relationship("GeneratedMusicAsset", back_populates="library_entry")
    source_game = relationship("Game", foreign_keys=[source_game_id])
    last_used_game = relationship("Game", foreign_keys=[last_used_game_id])

    __table_args__ = (
        Index(
            "ix_music_library_lookup",
            "status",
            "provider",
            "model",
            "scene_type",
            "mood",
            "energy",
        ),
        Index(
            "ix_music_library_loopable_duration",
            "loopable",
            "duration_ms",
        ),
        Index(
            "ix_music_library_status_updated",
            "status",
            "updated_at",
        ),
    )


class GameIdWatermark(Base):
    """One SQLite counter, independent of live games and rewindable state."""

    __tablename__ = "game_id_watermark"
    singleton: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    highest: Mapped[int] = mapped_column(nullable=False)


def _legacy_game_id_floor(connection: Connection) -> int:
    """Include orphaned foreign keys left by older SQLite deletions."""
    available = set(inspect(connection).get_table_names())
    columns = [Game.__table__.c.game_id]
    for table in Base.metadata.tables.values():
        if table.name in available:
            columns.extend(
                key.parent for key in table.foreign_keys
                if key.target_fullname == "games.game_id"
            )
    floor = max(int(connection.scalar(select(func.max(column))) or 0) for column in columns)
    # Older narration jobs/assets store the game in JSON rather than an FK.
    # Stream bytes once so neither JSON1 nor decoding malformed historical
    # rows can prevent creating a save. Only accept browser-safe numeric ids.
    for model in (VoiceReadingJob, GeneratedVoiceAsset):
        if model.__tablename__ not in available:
            continue
        query = select(model.__table__.c.context_json.cast(LargeBinary))
        with connection.execute(query) as rows:
            for raw in rows.scalars():
                try:
                    context = json.loads(raw)
                except (TypeError, ValueError, RecursionError):
                    continue
                candidate = context.get("game_id") if isinstance(context, dict) else None
                if type(candidate) is int and 0 < candidate < 2**53:
                    floor = max(floor, candidate)
    return floor


@event.listens_for(Game, "before_insert")
@event.listens_for(Game, "before_delete")
def _reserve_sqlite_game_id(_mapper: Any, connection: Connection, game: Game) -> None:
    """Keep auto-assigned ids monotonic on old INTEGER PRIMARY KEY tables."""
    if connection.dialect.name != "sqlite":
        return
    # The first write serializes initial seeding and allocation with deletion,
    # including when two processes are opening a legacy database concurrently.
    counter = cast(Table, GameIdWatermark.__table__)
    created = connection.execute(
        counter.insert().prefix_with("OR IGNORE").values(singleton=1, highest=0)
    )
    floor = 0
    if created.rowcount:
        floor = _legacy_game_id_floor(connection)
        # Older binaries bypass this mapper hook. Remember their allocations
        # even when they delete the game again before this version restarts.
        connection.exec_driver_sql(
            "CREATE TRIGGER IF NOT EXISTS remember_game_id AFTER INSERT ON games "
            "BEGIN UPDATE game_id_watermark SET highest = NEW.game_id "
            "WHERE singleton = 1 AND highest < NEW.game_id; END"
        )
    if game.game_id is None:
        # A restored backup or a legacy writer can have added live rows.
        floor = max(floor, int(connection.scalar(select(func.max(Game.game_id))) or 0))
    else:
        # Explicit imports keep their ids. Reserve even a pre-upgrade game
        # deleted before the first allocation.
        floor = max(floor, int(game.game_id))
    updated = counter.update().where(counter.c.singleton == 1)
    connection.execute(
        updated.values(highest=func.max(counter.c.highest, floor) + int(game.game_id is None))
    )
    if game.game_id is None:
        game.game_id = connection.execute(
            select(counter.c.highest).where(counter.c.singleton == 1)
        ).scalar_one()


# Create engine and session
# 使用 settings.get_database_url() 支持云数据库
database_url = settings.get_database_url()

# C-03: 增强连接池配置
if database_url.startswith("postgresql"):
    engine = create_engine(
        database_url,
        echo=False,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
        pool_recycle=3600,
    )
else:
    engine = create_engine(
        database_url,
        echo=False,
        pool_pre_ping=True,
        connect_args={"check_same_thread": False, "timeout": 30},
    )

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    """Initialize database tables and performance indexes."""
    Base.metadata.create_all(engine, checkfirst=True)
    _ensure_legacy_columns()
    # ★ 自动创建性能优化索引（向后兼容：已存在则跳过）
    try:
        from src.database.add_performance_indexes import create_performance_indexes

        create_performance_indexes()  # type: ignore[no-untyped-call]
    except Exception:
        # 索引创建失败不应阻塞应用启动
        import logging

        logging.getLogger(__name__).warning(
            "Failed to create performance indexes", exc_info=True
        )


def _restore_live_image_scopes(connection: Connection) -> None:
    # Only the active key on an in-flight job records the original branch
    # and revision. An old worker can still finish and clear it after upgrade.
    rows = connection.execute(
        text(
            "SELECT job_id, game_id, entity_type, name, active_key FROM collection_image_jobs "
            "WHERE source_scope IS NULL AND active_key IS NOT NULL AND status IN ('queued', 'running')"
        )
    ).all()
    for job_id, game_id, kind, name, key in rows:
        suffix = f":{game_id}:{kind}:{name}"
        if not isinstance(key, str) or not key.endswith(suffix):
            continue
        prefix = key[:-len(suffix)]
        try:
            source = json.loads(prefix)
        except (ValueError, RecursionError):
            continue
        if not isinstance(source, list) or len(source) != 2:
            continue
        branch, revision = source
        if branch is not None and not isinstance(branch, str):
            continue
        if type(revision) is not int or revision < 1 or json.dumps(source) != prefix:
            continue
        # Leave updated_at unchanged so stale tasks still expire on time.
        connection.execute(
            text(
                "UPDATE collection_image_jobs SET source_scope = :scope "
                "WHERE job_id = :job AND active_key = :key AND source_scope IS NULL "
                "AND status IN ('queued', 'running')"
            ),
            {"job": job_id, "key": key, "scope": prefix + ":"},
        )


def _ensure_legacy_columns() -> None:
    """Add compatible columns to existing SQLite and PostgreSQL databases."""
    legacy_columns = {
        "game_states": {"collection_images": "JSON"},
        "collection_image_jobs": {"result_fingerprint": "VARCHAR(64)", "source_scope": "TEXT"},
        "story_video_jobs": {"provider_model": "VARCHAR(40)", "playback_url": "TEXT"},
        "games": {
            "narrative_style_id": "VARCHAR",
            "constraint_level": "VARCHAR DEFAULT 'expert'",
        },
        "character_presets": {
            "narrative_style_id": "VARCHAR DEFAULT 'chinese_classic_saga'",
            "constraint_level": "VARCHAR DEFAULT 'expert'",
        },
        "scene_images": {
            "story_date": "VARCHAR(10)",
            "day_index": "INTEGER",
            "source_key": "VARCHAR(64)",
        },
        "story_casts": {"design_limit": "INTEGER DEFAULT 0 NOT NULL"},
        "voice_reading_settings": {
            "selected_speed": "FLOAT DEFAULT 1.0 NOT NULL",
            "speech_controls": "JSON",
        },
        "voice_reading_jobs": {
            "dedupe_key": "VARCHAR(128)",
            "asset_version": "INTEGER DEFAULT 1 NOT NULL",
        },
        "generated_voice_assets": {
            "asset_version": "INTEGER DEFAULT 1 NOT NULL",
        },
        "voice_reading_segments": {
            "start_ms": "INTEGER",
            "end_ms": "INTEGER",
        },
        "daily_world_projections": {
            "repair_audit_id": "INTEGER",
            "repair_selected_option_index": "INTEGER",
        },
    }

    with engine.begin() as connection:
        inspector = inspect(connection)
        available_tables = set(inspector.get_table_names())
        for table_name, columns in legacy_columns.items():
            if table_name not in available_tables:
                continue
            existing = {
                str(column["name"]) for column in inspector.get_columns(table_name)
            }
            for column_name, column_type in columns.items():
                if column_name not in existing:
                    alter_query = (
                        'ALTER TABLE "'
                        + table_name
                        + '" ADD COLUMN "'
                        + column_name
                        + '" '
                        + column_type
                    )
                    connection.execute(text(alter_query))
            if (
                table_name == "collection_image_jobs"
                and "source_scope" not in existing
                and {"job_id", "game_id", "entity_type", "name", "active_key", "status"} <= existing
            ):
                _restore_live_image_scopes(connection)
        connection.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "ix_voice_reading_jobs_dedupe_key_runtime "
                "ON voice_reading_jobs (dedupe_key)"
            )
        )
        if "daily_world_projections" in available_tables:
            connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS "
                    "ix_daily_world_projections_repair_audit_id_runtime "
                    "ON daily_world_projections (repair_audit_id)"
                )
            )


@contextmanager
def get_db() -> Generator[Session, None, None]:
    """Get database session as context manager."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def with_db_session(func: F) -> F:
    """
    Decorator that injects a database session as the first argument.

    Usage:
        @with_db_session
        def some_method(self, db: Session, other_args):
            # Use db session
            pass

    The decorator handles session creation and cleanup automatically.
    If 'db' is explicitly passed in kwargs, it will be used directly
    (useful for testing with custom sessions).
    """
    from functools import wraps

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        # If db is explicitly passed, use it directly (testing support)
        if "db" in kwargs:
            return func(*args, **kwargs)

        # Otherwise create a new session
        db = SessionLocal()
        try:
            return func(*args, db=db, **kwargs)
        finally:
            db.close()

    return cast(F, wrapper)
