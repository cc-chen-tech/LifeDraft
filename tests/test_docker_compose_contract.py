"""契约测试 — docker-compose.ecs.yml 配置验证

验证服务定义、healthcheck 和网络配置符合预期。
"""

from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit]


class TestDockerComposeContract:
    """契约测试：docker-compose 配置"""

    @pytest.fixture
    def compose(self):
        with open("docker-compose.ecs.yml") as f:
            return yaml.safe_load(f)

    def test_music_api_runtime_is_removed(self, compose):
        """退役的网易云运行组件不得继续部署。"""
        services = compose.get("services", {})
        assert "music-api" not in services
        assert "story2-music" not in str(compose)

    def test_only_backend_samples_story_checks_and_allows_zero(self, compose):
        """Production samples decisions only. An explicit zero must survive Compose."""
        key = "STORY_POLICY_SHADOW_PERCENT"
        settings = {
            name: [line for line in service.get("environment", []) if line.startswith(key + "=")]
            for name, service in compose["services"].items()
        }
        assert settings.pop("backend") == ['STORY_POLICY_SHADOW_PERCENT=${STORY_POLICY_SHADOW_PERCENT-5}']
        assert not any(settings.values())

    def test_backend_has_healthcheck(self, compose):
        """backend 服务必须有 healthcheck"""
        services = compose.get("services", {})
        backend = services.get("backend", {})
        assert "healthcheck" in backend, "backend 必须配置 healthcheck"

    def test_story_upload_limit_is_scoped_and_the_live_mount_is_checked(self, compose):
        for name in ("ecs-nginx.conf", "ecs-nginx-http.conf"):
            config = Path("nginx", name).read_text()
            route = config.split("location = /api/story-imports {", 1)[1].split("}", 1)[0]
            assert "client_max_body_size 10m;" in route
            assert "proxy_request_buffering off;" in route
            assert "proxy_pass http://backend;" in route
            assert config.count("client_max_body_size 10m;") == 1
        labels = compose["services"]["nginx"]["labels"]
        assert "STORY_NGINX_CONFIG_REVISION" in labels["live.story101.nginx-config"]
        deploy = Path("scripts/deploy.sh").read_text()
        assert 'STORY_NGINX_CONFIG_REVISION="$(git hash-object nginx/ecs-nginx.conf)"' in deploy
        assert "exec -T nginx cat /etc/nginx/nginx.conf" in deploy
        assert "cmp nginx/ecs-nginx.conf -" in deploy

    def test_nginx_depends_on_backend(self, compose):
        """nginx 必须依赖 backend"""
        services = compose.get("services", {})
        nginx = services.get("nginx", {})
        depends_on = nginx.get("depends_on", [])
        assert "backend" in depends_on, "nginx 必须依赖 backend"

    def test_all_services_use_same_network(self, compose):
        """所有服务必须使用同一个网络"""
        services = compose.get("services", {})
        networks = compose.get("networks", {})
        network_name = list(networks.keys())[0] if networks else "story2-network"
        for name, svc in services.items():
            svc_nets = svc.get("networks", [])
            assert network_name in svc_nets, f"{name} 必须使用 {network_name} 网络"

    def test_services_do_not_pin_container_names(self, compose):
        """Compose 服务不能固定容器名，避免不同项目互相覆盖。"""
        for name, service in compose.get("services", {}).items():
            assert "container_name" not in service, (
                f"{name} 不应设置 container_name；容器名必须由 Compose project 管理"
            )
