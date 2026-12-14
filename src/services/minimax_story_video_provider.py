"""MiniMax text-to-video transport for the story preview."""

import os
from typing import Optional
from urllib.parse import quote, urlsplit

import httpx


class StoryVideoProviderError(Exception):
    pass


def video_api_key() -> str:
    dedicated = os.getenv("STORY_VIDEO_MINIMAX_API_KEY", "").strip()
    if dedicated:
        return dedicated
    if video_base_url() in {"https://api.minimaxi.com", "https://api.minimax.io"}:
        return os.getenv("MINIMAX_API_KEY", "").strip()
    return ""


def video_base_url() -> str:
    return os.getenv("STORY_VIDEO_MINIMAX_BASE_URL", "https://api.minimaxi.com").rstrip("/")


class MiniMaxStoryVideoProvider:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = video_base_url()

    def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = httpx.request(
                method,
                f"{self.base_url}/{path}",
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=12,
                **kwargs,
            )
            response.raise_for_status()
            data = response.json()
            if isinstance(data, dict) and (not path.startswith("v1/") or data["base_resp"]["status_code"] == 0):
                return data
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as error:
            raise StoryVideoProviderError from error
        raise StoryVideoProviderError

    def submit(self, story: str) -> str:
        prompt = (
            "将以下虚构剧情表现为一个连续的影视镜头，聚焦一个可见的动作或场景。"
            "保持画面符合故事时代，不加字幕或文字。\n" + story[:1500]
        )
        result = self._request(
            "POST", "v2/video_generation",
            json={
                "model": "MiniMax-H3",
                "content": [{"type": "text", "text": prompt}],
                "ratio": "16:9",
                "duration": 6,
                "resolution": "768P",
            },
        )
        task_id = result.get("task_id")
        if isinstance(task_id, str) and 0 < len(task_id) <= 128:
            return task_id
        raise StoryVideoProviderError

    def query_h3(self, task_id: str) -> tuple[str, Optional[str]]:
        result = self._request("GET", f"v2/query/video_generation/{quote(task_id, safe='')}")
        task = result.get("task")
        if not isinstance(task, dict) or task.get("id") != task_id:
            raise StoryVideoProviderError
        status = task.get("status")
        if status == "succeeded":
            content = task.get("content")
            url = content.get("url") if isinstance(content, dict) else None
            return "ready", self._https_url(url)
        if status in ("failed", "cancelled"):
            return "failed", None
        if status in ("queued", "running"):
            return "processing", None
        raise StoryVideoProviderError

    def query_legacy(self, task_id: str) -> tuple[str, Optional[str]]:
        result = self._request("GET", "v1/query/video_generation", params={"task_id": task_id})
        status = result.get("status")
        file_id = result.get("file_id")
        if status == "Success" and isinstance(file_id, str) and 0 < len(file_id) <= 128:
            return "ready", file_id
        if status == "Fail":
            return "failed", None
        if status in ("Preparing", "Queueing", "Processing"):
            return "processing", None
        raise StoryVideoProviderError

    def playback_url(self, file_id: str) -> str:
        result = self._request("GET", "v1/files/retrieve", params={"file_id": file_id})
        file = result.get("file")
        url = file.get("download_url") if isinstance(file, dict) else None
        return self._https_url(url)

    @staticmethod
    def _https_url(url: object) -> str:
        if isinstance(url, str):
            try:
                parsed = urlsplit(url)
                if parsed.scheme == "https" and parsed.hostname and not parsed.username:
                    return url
            except ValueError as error:
                raise StoryVideoProviderError from error
        raise StoryVideoProviderError
