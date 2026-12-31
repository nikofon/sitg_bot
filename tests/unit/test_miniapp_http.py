import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from sitg_bot.application.contracts import (
    ActionCode,
    ApplicationPrincipal,
    GatewayResponse,
)
from sitg_bot.application.gateway import ApplicationGateway
from sitg_bot.miniapp_http import MiniAppHttpServer
from sitg_bot.services.matchmaking import LobbyReadinessError
from sitg_bot.services.miniapp_auth import (
    MiniAppSecurityPolicy,
    MiniAppSessionContext,
    MiniAppSessionCredentials,
)


def test_lobby_http_error_preserves_the_specific_reason_and_counts() -> None:
    response = MiniAppHttpServer._gateway_response(GatewayResponse(
        action=ActionCode.LOBBY_START,
        correlation_id=UUID(int=1),
        ok=False,
        error=ApplicationGateway._error(
            LobbyReadinessError("insufficient_fresh_content", {"available": 1, "required": 3}),
            action=ActionCode.LOBBY_START,
        ),
    ))

    assert response.status == 400
    error = json.loads(response.text)["error"]
    assert error["message_key"] == "lobby.readiness.insufficient_fresh_content"
    assert error["details"] == {"available": 1, "required": 3}


@pytest.mark.parametrize("origin,refresh,same_site", [
    ("https://mini.example.test", False, "None"),
    ("https://mini.example.test", True, "None"),
    ("https://website.example.test", True, "Strict"),
])
async def test_session_cookie_policy_on_creation_and_refresh(origin, refresh, same_site) -> None:
    credentials = MiniAppSessionCredentials(
        "test-session", "test-csrf", datetime.now(UTC) + timedelta(minutes=15), "en"
    )
    auth = FakeAuth()
    auth.security_policy = MiniAppSecurityPolicy(frozenset({
        "https://mini.example.test", "https://website.example.test",
    }))
    auth.create_session = AsyncMock(return_value=credentials)
    auth.refresh_session = AsyncMock(return_value=credentials)
    http = MiniAppHttpServer(
        auth, FakeGateway(), website_origins={"https://website.example.test"}
    )
    http._json_body = AsyncMock(return_value={"init_data": "signed-init-data"})
    path = "/api/miniapp/session/refresh" if refresh else "/api/miniapp/session"
    request = make_mocked_request("POST", path, headers={
        "Origin": origin, "Content-Type": "application/json",
        "Cookie": "__Host-sitg_session=test-session",
        "X-CSRF-Token": "test-csrf", "X-Idempotency-Key": "test-refresh",
    })

    response = await http._headers(
        request, http._refresh_session if refresh else http._create_session
    )

    assert response.status == 200
    cookie = response.cookies["__Host-sitg_session"]
    assert cookie["samesite"] == same_site
    assert cookie["secure"] and cookie["httponly"]
    assert cookie["path"] == "/" and not cookie["domain"]
    assert "session_token" not in json.loads(response.text)
    if refresh:
        auth.refresh_session.assert_awaited_once_with(
            "test-session", origin=origin, csrf_token="test-csrf",
            idempotency_key="test-refresh", content_type="application/json",
        )
    else:
        auth.create_session.assert_awaited_once_with("signed-init-data", origin=origin)


@pytest.mark.parametrize("path", [
    "tournaments?role=player", "players/00000000-0000-0000-0000-000000000005",
    "library", "manager/tournaments/ref/settings", "index.html",
])
async def test_miniapp_entry_pages_require_revalidation(tmp_path: Path, path: str) -> None:
    (tmp_path / "index.html").write_text('<script src="/assets/current.js"></script>')
    http = MiniAppHttpServer(FakeAuth(), FakeGateway(), web_dist=tmp_path)
    request = make_mocked_request("GET", f"/{path}", match_info={"path": path.split("?")[0]})

    response = await http._headers(request, http._static)

    assert isinstance(response, web.FileResponse)
    assert response.headers["Cache-Control"] == "no-cache"


@pytest.mark.parametrize(
    ("path", "cache_control"),
    [
        ("assets/index-DVTqsAUJ.js", "public, max-age=31536000, immutable"),
        ("assets/index-Dy3l3TP3.css", "public, max-age=31536000, immutable"),
        ("assets/logo-Abc123_-.svg", "public, max-age=31536000, immutable"),
        ("assets/config.js", "no-cache"),
        ("assets/page-12345678.html", "no-cache"),
        ("index-12345678.js", "no-cache"),
        ("favicon.ico", "no-cache"),
        ("index.html", "no-cache"),
        ("license.html", "no-cache"),
    ],
)
async def test_static_file_cache_policy(tmp_path: Path, path: str, cache_control: str) -> None:
    asset = tmp_path / path
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_text("test content")
    http = MiniAppHttpServer(FakeAuth(), FakeGateway(), web_dist=tmp_path)
    request = make_mocked_request("GET", f"/{path}", match_info={"path": path})

    response = await http._headers(request, http._static)

    assert response.headers["Cache-Control"] == cache_control


async def test_html_revalidation_and_new_build(tmp_path: Path) -> None:
    index = tmp_path / "index.html"
    index.write_text('<script src="/assets/old-12345678.js"></script>')
    http = MiniAppHttpServer(FakeAuth(), FakeGateway(), web_dist=tmp_path)
    async with TestClient(TestServer(http.application)) as client:
        first = await client.get("/tournaments?role=player&_launch=1")
        assert first.status == 200
        assert first.headers["Cache-Control"] == "no-cache"
        assert "old-12345678.js" in await first.text()
        etag = first.headers["ETag"]

        cached = await client.get(
            "/tournaments?role=player&_launch=1", headers={"If-None-Match": etag}
        )
        assert cached.status == 304
        assert cached.headers["Cache-Control"] == "no-cache"
        assert await cached.read() == b""

        index.write_text('<script src="/assets/current-87654321.js"></script>')
        updated = await client.get(
            "/tournaments?role=player&_launch=1", headers={"If-None-Match": etag}
        )
        assert updated.status == 200
        assert updated.headers["ETag"] != etag
        assert "current-87654321.js" in await updated.text()

        api = await client.get("/api/miniapp/routes/resolve?path=/tournaments", headers={
            "Origin": "https://mini.example.test", "Cookie": "__Host-sitg_session=test-session",
        })
        assert api.status == 200
        assert api.headers["Cache-Control"] == "no-store"


async def test_missing_build_assets_do_not_fall_back_to_html(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text('<script src="/assets/current.js"></script>')
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "current.js").write_text("document.body.dataset.loaded = 'true';")
    http = MiniAppHttpServer(FakeAuth(), FakeGateway(), web_dist=tmp_path)
    current = make_mocked_request(
        "GET", "/assets/current.js", match_info={"path": "assets/current.js"}
    )
    assert isinstance(await http._static(current), web.FileResponse)

    for name in ("previous.js", "previous.css"):
        request = make_mocked_request(
            "GET", f"/assets/{name}", match_info={"path": f"assets/{name}"}
        )
        with pytest.raises(web.HTTPNotFound):
            await http._static(request)


class FakeAuth:
    security_policy = MiniAppSecurityPolicy(frozenset({"https://mini.example.test"}))

    async def authorize_request(
        self, session_token: str, **values: object
    ) -> MiniAppSessionContext:
        assert session_token == "test-session"
        return MiniAppSessionContext(
            session_id=UUID(int=1),
            principal=ApplicationPrincipal(player_id=UUID(int=2), telegram_user_id=42),
            bot_id=123,
            environment="test",
            origin="https://mini.example.test",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            action=values["action"],  # type: ignore[arg-type]
            idempotency_key=values.get("idempotency_key"),  # type: ignore[arg-type]
            registration_status="active",
            telegram_public=False,
            preferred_locale="en",
        )


class FakeGateway:
    def __init__(self) -> None:
        self.requests = []

    async def execute(self, principal: ApplicationPrincipal, request: object) -> GatewayResponse:
        self.requests.append(request)
        operation = request.operation  # type: ignore[attr-defined]
        if operation.action == ActionCode.PACKET_REUPLOAD_PREPARE:
            data = {"draft_id": str(UUID(int=31)), "status": "uploaded"}
        elif operation.action == ActionCode.LIBRARY_LIST:
            data = {"items": []}
        elif operation.action == ActionCode.TOURNAMENT_LIST:
            data = {
                "items": [
                    {
                        "id": str(UUID(int=10)),
                        "name": "Managed Cup",
                        "slug": "managed-cup",
                        "available_actions": ["info", "select_manager"],
                    }
                ],
                "next_cursor": "next-page",
                "total": 2,
                "navigation_version": 7,
            }
        elif operation.action == ActionCode.LOBBY_INFO:
            data = {
                "id": str(UUID(int=20)),
                "version": 3,
                "status": "assembling",
                "available_actions": ["ready", "leave"],
                "members": [],
            }
            if operation.limit is not None:
                data = {"items": [], "next_cursor": None}
        elif operation.action == ActionCode.AUTHOR_CATALOGUE:
            data = {"kind": "authors", "state": "ready", "items": []}
        elif operation.action == ActionCode.AUTHOR_PROFILE:
            data = {"kind": "author_profile", "state": "ready",
                    "author": {"id": str(operation.author_id)}}
        elif operation.action == ActionCode.AUTHORS_SEARCH:
            data = {
                "items": [
                    {
                        "author_id": str(UUID(int=30)),
                        "display_name": "Ada Lovelace",
                        "authorship": {
                            "packet_count": 0,
                            "theme_count": 0,
                            "question_count": 0,
                            "packet_names": [],
                            "theme_names": [],
                            "tournament_names": [],
                            "years": [],
                        },
                    }
                ],
                "next_cursor": None,
            }
        elif operation.action == ActionCode.PLAYER_PROFILE:
            data = {
                "player": {"id": str(UUID(int=5)), "nickname": "Sample <b>Player</b>"},
                "rulesets": [{"key": "si", "name": "Своя игра"}],
                "ruleset_key": "si",
                "rating": {"value": 1010.5, "history": []},
                "stats": {
                    "games": 1,
                    "wins": 1,
                    "win_rate": 100.0,
                    "placements": [],
                },
                "si_question_stats": [],
                "games": [],
            }
        elif operation.action == ActionCode.PLAYER_GAME_RESULTS:
            data = {
                "game_id": str(UUID(int=40)),
                "player_id": str(UUID(int=5)),
                "tournament_name": None,
                "tournament_visible": False,
                "stage": None,
                "played_at": "2026-09-01T10:00:00+00:00",
                "participants": [],
                "themes": [],
            }
        elif operation.action == ActionCode.TOURNAMENT_PROFILE:
            data = {
                "type_key": "classic",
                "tournament": {"id": str(UUID(int=10)), "name": "Managed Cup", "slug": "cup"},
                "general": {"name": "Managed Cup"},
                "registrations": [],
                "participants": [],
                "games": {"kind": "classic", "stages": []},
                "leaders": {"kind": "classic", "stages": []},
            }
        elif operation.action == ActionCode.TOURNAMENT_PACKET_LIST:
            data = {
                "tournament_id": str(UUID(int=10)),
                "tournament_name": "Managed Cup",
                "items": [
                    {
                        "packet_id": str(UUID(int=30)),
                        "version_id": str(UUID(int=31)),
                        "name": "Assigned packet",
                        "year": 2024,
                        "published_at": "2026-01-01T00:00:00+00:00",
                        "lead_author": "Anna",
                        "authors": [],
                        "playable": True,
                        "blocked": False,
                        "library_viewable": True,
                        "total_play_unit_count": 5,
                        "fresh_play_unit_count": 3,
                    }
                ],
            }
            data["next_cursor"] = None
            if not operation.include_items:
                data["items"] = []
        elif operation.action in {ActionCode.PACKET_BLOCK, ActionCode.PACKET_UNBLOCK}:
            data = {
                "packet_id": str(operation.packet_id),
                "blocked": operation.action == ActionCode.PACKET_BLOCK,
            }
        elif operation.action == ActionCode.ONGOING_LIST:
            data = {
                "lobbies": [
                    {
                        "id": str(UUID(int=20)),
                        "version": 3,
                        "tournament_id": str(UUID(int=10)),
                        "tournament_name": "Autumn Cup",
                        "invitation_code": "a" * 32,
                        "max_players": 4,
                        "searching": False,
                        "members": [
                            {"display_name": "Alice", "role": "player", "ready": True}
                        ],
                        "selected_packets": [
                            {
                                "packet_id": str(UUID(int=30)),
                                "name": "Selected packet",
                                "fresh_play_unit_count": 2,
                                "total_play_unit_count": 5,
                            }
                        ],
                        "is_member": False,
                        "viewer_role": None,
                        "viewer_manages": False,
                    }
                ],
                "games": [
                    {
                        "id": str(UUID(int=21)),
                        "tournament_id": str(UUID(int=10)),
                        "tournament_name": "Autumn Cup",
                        "status": "active",
                        "phase": "reading",
                        "participant_count": 2,
                        "participants": ["Alice", "Bob"],
                        "observing": False,
                        "observing_policy": "unlimited",
                        "managed": False,
                        "fresh_content_count": 1,
                        "confirmation_required": True,
                        "can_observe": True,
                    }
                ],
            }
        elif operation.action == ActionCode.ADMIN_SUSPICION_LEDGER:
            data = {
                "items": [
                    {
                        "player_id": str(UUID(int=40)),
                        "display_name": "Suspicious",
                        "telegram_username": "suspicious",
                        "suspicion": 3,
                        "rulesets": [],
                        "reports": [],
                    }
                ]
            }
        elif operation.action == ActionCode.ADMIN_SUSPICION_INSPECT:
            data = {
                "player": {
                    "id": str(UUID(int=40)),
                    "display_name": "Suspicious",
                    "telegram_username": "suspicious",
                    "suspicion": 3,
                },
                "events": [],
            }
        elif operation.action == ActionCode.AUTHOR_LINK_MINE:
            data = {"items": [], "next_cursor": None}
        else:
            data = {"selected": True}
        return GatewayResponse(
            action=operation.action,
            correlation_id=request.metadata.correlation_id,  # type: ignore[attr-defined]
            ok=True,
            data=data,
        )


class FakeLaunchReferences:
    async def resolve(self, raw_reference: str, *, player_id: UUID) -> object:
        assert raw_reference == "opaque-reference"
        assert player_id == UUID(int=2)
        return SimpleNamespace(route="manager_settings", target_id=UUID(int=10))


class FakeLobbyLaunchReferences:
    async def resolve(self, raw_reference: str, *, player_id: UUID) -> object:
        assert raw_reference == "opaque-lobby"
        assert player_id == UUID(int=2)
        return SimpleNamespace(route="lobby", target_id=UUID(int=20))


class FakeManagementLaunchReferences:
    async def resolve(self, raw_reference: str, *, player_id: UUID) -> object:
        assert raw_reference == "opaque-reference"
        assert player_id == UUID(int=2)
        return SimpleNamespace(route="manager_management", target_id=UUID(int=10))


@pytest.mark.parametrize("command", ["preview", "add"])
async def test_existing_packet_uses_launch_scope(command):
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(), gateway, launch_references=FakeManagementLaunchReferences()
    )
    request = make_mocked_request(
        "POST", f"/api/miniapp/manager/tournaments/opaque-reference/existing-packets/{command}",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "existing-packet-test",
        },
        match_info={"launch_ref": "opaque-reference", "command": command},
    )
    body = {"packet_id": str(UUID(int=30)), "tournament_id": str(UUID(int=99))}
    if command == "add":
        body["expected_version_id"] = str(UUID(int=31))
    request._read_bytes = json.dumps(body).encode()
    result = await http._existing_packet(request)
    assert result.status == 200
    operation = gateway.requests[0].operation
    assert operation.tournament_id == UUID(int=10)
    assert operation.packet_id == UUID(int=30)
    assert operation.action == (
        ActionCode.PACKET_EXISTING_ADD if command == "add" else ActionCode.PACKET_EXISTING_PREVIEW
    )
    if command == "add":
        assert operation.expected_version_id == UUID(int=31)
        assert gateway.requests[0].metadata.idempotency_key == "existing-packet-test"


@pytest.mark.parametrize(
    "command, action",
    [
        ("delete", ActionCode.PACKET_MANAGEMENT_DELETE),
        ("release", ActionCode.PACKET_MANAGEMENT_RELEASE),
        ("save", ActionCode.PACKET_MANAGEMENT_UPDATE),
        ("reupload", ActionCode.PACKET_REUPLOAD_PREPARE),
    ],
)
async def test_packet_management_mutations_use_launch_scope_and_write_guards(command, action):
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),
        gateway,
        launch_references=FakeManagementLaunchReferences(),
        selection_notifier=SimpleNamespace(bot_username=AsyncMock(return_value="sitg_test_bot")),
    )
    request = make_mocked_request(
        "POST",
        f"/api/miniapp/manager/tournaments/opaque-reference/packets/{UUID(int=30)}/{command}",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "packet-mutation-test",
        },
        match_info={
            "launch_ref": "opaque-reference",
            "assignment_id": str(UUID(int=30)),
            "command": command,
        },
    )
    body = {
        "expected_version": 3,
        "tournament_id": str(UUID(int=99)),
        "assignment_id": str(UUID(int=99)),
    }
    if command == "save":
        body.update(content={}, changes={}, field_author_ids={})
    request._read_bytes = json.dumps(body).encode()
    result = await http._management_packet(request)
    assert result.status == 200
    operation = gateway.requests[0].operation
    assert operation.action == action
    assert operation.tournament_id == UUID(int=10)
    assert operation.assignment_id == UUID(int=30)
    assert operation.expected_version == 3
    assert gateway.requests[0].metadata.idempotency_key == "packet-mutation-test"
    if command == "reupload":
        assert json.loads(result.text)["intake_url"] == (
            f"https://t.me/sitg_test_bot?start=reupload_{UUID(int=31).hex}"
        )


@pytest.mark.parametrize("references", [FakeLaunchReferences, FakeManagementLaunchReferences])
@pytest.mark.parametrize("command,values", [
    ("start", {}),
    ("seed", {"mode": "automatic", "strategy": "best"}),
    ("seed", {"mode": "automatic", "strategy": "average"}),
    ("seed", {"mode": "random"}),
    ("seed", {"mode": "manual", "seeds": [[str(UUID(int=1)), None]]}),
])
async def test_classic_mutation_binds_target_and_write_guards(references, command, values):
    gateway = FakeGateway()
    http = MiniAppHttpServer(FakeAuth(), gateway, launch_references=references())
    request = make_mocked_request(
        "POST",
        "/api/miniapp/manager/tournaments/opaque-reference/classic",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "classic-start",
        },
        match_info={"launch_ref": "opaque-reference"},
    )
    request._read_bytes = json.dumps(
        {
            "tournament_id": str(UUID(int=99)),
            "command": command,
            "kind": "first",
            "expected_version": 5,
            "values": values,
        }
    ).encode()
    result = await http._update_classic(request)
    assert result.status == 200
    operation = gateway.requests[0].operation
    assert operation.tournament_id == UUID(int=10)
    assert operation.action == ActionCode.TOURNAMENT_CLASSIC_UPDATE
    assert operation.expected_version == 5
    assert operation.command == command
    assert all(operation.values[key] == value for key, value in values.items())
    assert gateway.requests[0].metadata.idempotency_key == "classic-start"


async def test_tournament_start_binds_target_and_write_guards():
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(), gateway, launch_references=FakeManagementLaunchReferences()
    )
    request = make_mocked_request(
        "POST", "/api/miniapp/manager/tournaments/opaque-reference/start",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf", "X-Idempotency-Key": "tournament-start",
        },
        match_info={"launch_ref": "opaque-reference"},
    )
    request._read_bytes = json.dumps({
        "tournament_id": str(UUID(int=99)), "expected_version": 5,
    }).encode()
    result = await http._start_tournament(request)
    assert result.status == 200
    operation = gateway.requests[0].operation
    assert operation.tournament_id == UUID(int=10)
    assert operation.action == ActionCode.TOURNAMENT_START
    assert operation.expected_version == 5
    assert gateway.requests[0].metadata.idempotency_key == "tournament-start"


async def test_packet_management_rejects_lobby_launch_reference():
    http = MiniAppHttpServer(
        FakeAuth(), FakeGateway(), launch_references=FakeLobbyLaunchReferences()
    )
    request = make_mocked_request(
        "GET",
        f"/api/miniapp/manager/tournaments/opaque-lobby/packets/{UUID(int=30)}",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
        match_info={"launch_ref": "opaque-lobby", "assignment_id": str(UUID(int=30))},
    )
    with pytest.raises(LookupError):
        await http._management_packet(request)


class FakeSelectionNotifier:
    def __init__(self) -> None:
        self.notifications: list[tuple[int, object]] = []
        self.closed = False

    async def notify_selected(self, telegram_user_id: int, navigation_payload: object) -> None:
        self.notifications.append((telegram_user_id, navigation_payload))

    async def close(self) -> None:
        self.closed = True


async def test_tournament_route_resolves_role_filters_and_pagination() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    request = make_mocked_request(
        "GET",
        (
            "/api/miniapp/routes/resolve?path="
            "/tournaments?role=manager%26relationship=managed%26search=cup%26order=name_asc"
            "%26ruleset=7o3x"
        ),
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )
    response = await http._resolve_route(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["locale"] == "en"
    assert payload["resource"]["role"] == "manager"
    assert payload["resource"]["navigation_version"] == 7
    assert payload["resource"]["items"][0]["available_actions"] == [
        "info",
        "select_manager",
    ]
    assert payload["pagination"] == {"next": "next-page"}
    operation = gateway.requests[0].operation
    assert operation.relationship == "managed"
    assert operation.search == "cup"
    assert operation.order == "name_asc"
    assert operation.ruleset_key == "7o3x"


async def test_player_profile_route_resolves_ruleset_selection() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    player_id = UUID(int=5)
    request = make_mocked_request(
        "GET",
        f"/api/miniapp/routes/resolve?path=/players/{player_id}%3Fruleset=si",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )
    response = await http._resolve_route(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["authorization"] == {"allowed": True}
    assert payload["resource"]["kind"] == "player_profile"
    assert payload["resource"]["player"]["id"] == str(player_id)
    assert payload["resource"]["ruleset_key"] == "si"
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.PLAYER_PROFILE
    assert operation.player_id == player_id
    assert operation.ruleset_key == "si"


async def test_player_game_route_resolves_theme_grids_without_content() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    player_id = UUID(int=5)
    game_id = UUID(int=40)
    request = make_mocked_request(
        "GET",
        f"/api/miniapp/routes/resolve?path=/players/{player_id}/games/{game_id}",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )
    response = await http._resolve_route(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["resource"]["kind"] == "player_game"
    assert payload["resource"]["game_id"] == str(game_id)
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.PLAYER_GAME_RESULTS
    assert operation.player_id == player_id
    assert operation.game_id == game_id


async def test_tournament_profile_route_resolves_sections() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    tournament_id = UUID(int=10)
    request = make_mocked_request(
        "GET",
        f"/api/miniapp/routes/resolve?path=/tournaments/{tournament_id}",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )
    response = await http._resolve_route(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["resource"]["kind"] == "tournament_profile"
    assert payload["resource"]["state"] == "ready"
    assert payload["resource"]["type_key"] == "classic"
    assert payload["resource"]["games"]["kind"] == "classic"
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.TOURNAMENT_PROFILE
    assert operation.tournament_id == tournament_id


async def test_tournament_packets_route_resolves_listing() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    tournament_id = UUID(int=10)
    request = make_mocked_request(
        "GET",
        f"/api/miniapp/routes/resolve?path=/tournaments/{tournament_id}/packets",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )
    response = await http._resolve_route(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["resource"]["kind"] == "tournament_packets"
    assert payload["resource"]["items"] == []
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.TOURNAMENT_PACKET_LIST
    assert operation.tournament_id == tournament_id
    assert operation.include_items is False


@pytest.mark.parametrize("listing", ["lobby", "tournament"])
async def test_packet_page_authenticates_and_passes_filters_cursor_and_limit(listing):
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(), gateway, launch_references=FakeLobbyLaunchReferences(),
    )
    match_info = ({"launch_ref": "opaque-lobby"} if listing == "lobby"
                  else {"tournament_id": str(UUID(int=10))})
    request = make_mocked_request(
        "GET", f"/packets?name=Alpha&author=Anna&year_from=2020&publication_to=2026"
        f"&cursor={UUID(int=50)}&limit=25", match_info=match_info,
        headers={"Origin": "https://mini.example.test",
                 "Cookie": "__Host-sitg_session=test-session"},
    )
    response = await (http._lobby_packet_page(request) if listing == "lobby"
                      else http._tournament_packet_page(request))
    assert response.status == 200
    assert "next_cursor" in json.loads(response.text)
    operation = gateway.requests[0].operation
    assert (operation.name, operation.author, operation.year_from, operation.publication_to) == (
        "Alpha", "Anna", 2020, 2026,
    )
    assert operation.cursor == UUID(int=50)
    assert operation.limit == 25


@pytest.mark.parametrize("query", ["limit=26", "limit=0", "cursor=invalid", "year_from=999"])
async def test_packet_page_rejects_invalid_query(query):
    gateway = FakeGateway()
    http = MiniAppHttpServer(FakeAuth(), gateway)
    request = make_mocked_request(
        "GET", f"/packets?{query}", match_info={"tournament_id": str(UUID(int=10))},
        headers={"Origin": "https://mini.example.test",
                 "Cookie": "__Host-sitg_session=test-session"},
    )
    response = await http._headers(request, http._tournament_packet_page)
    assert response.status == 400
    assert not gateway.requests


async def test_tournament_packet_block_mutation_maps_command() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    packet_id = UUID(int=30)
    request = make_mocked_request(
        "POST",
        f"/api/miniapp/tournaments/{UUID(int=10)}/packets/{packet_id}/block",
        match_info={
            "tournament_id": str(UUID(int=10)),
            "packet_id": str(packet_id),
            "command": "block",
        },
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "idempotency-key-1",
            "Content-Type": "application/json",
        },
    )
    response = await http._packet_block(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["blocked"] is True
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.PACKET_BLOCK
    assert operation.packet_id == packet_id


async def test_tournament_packet_unknown_command_is_not_found() -> None:
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        FakeGateway(),  # type: ignore[arg-type]
    )
    request = make_mocked_request(
        "POST",
        f"/api/miniapp/tournaments/{UUID(int=10)}/packets/{UUID(int=30)}/archive",
        match_info={
            "tournament_id": str(UUID(int=10)),
            "packet_id": str(UUID(int=30)),
            "command": "archive",
        },
        headers={"Content-Type": "application/json"},
    )
    with pytest.raises(web.HTTPNotFound):
        await http._packet_block(request)


async def test_ongoing_route_resolves_lobbies_and_games() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    request = make_mocked_request(
        "GET",
        "/api/miniapp/routes/resolve?path=/ongoing",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )
    response = await http._resolve_route(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["authorization"] == {"allowed": True}
    assert payload["resource"]["kind"] == "ongoing"
    assert payload["resource"]["state"] == "ready"
    assert payload["resource"]["lobbies"][0]["tournament_name"] == "Autumn Cup"
    assert payload["resource"]["lobbies"][0]["invitation_code"] == "a" * 32
    assert payload["resource"]["games"][0]["can_observe"] is True
    assert payload["resource"]["games"][0]["confirmation_required"] is True
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.ONGOING_LIST


async def test_ongoing_lobby_join_maps_write_operation_with_guards() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    request = make_mocked_request(
        "POST",
        "/api/miniapp/ongoing/lobbies/join",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "ongoing-join-test",
        },
    )
    request._read_bytes = json.dumps(
        {"invitation_code": "a" * 32, "role": "observer", "confirm_fresh": True}
    ).encode()
    response = await http._join_ongoing_lobby(request)

    assert response.status == 200
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.LOBBY_JOIN
    assert operation.invitation_code == "a" * 32
    assert operation.role == "observer"
    assert operation.confirm_fresh is True
    assert gateway.requests[0].metadata.idempotency_key == "ongoing-join-test"


async def test_ongoing_game_observe_maps_write_operation_with_guards() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    game_id = UUID(int=21)
    request = make_mocked_request(
        "POST",
        f"/api/miniapp/ongoing/games/{game_id}/observe",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "ongoing-observe-test",
        },
        match_info={"game_id": str(game_id)},
    )
    request._read_bytes = json.dumps({"confirm_fresh": True}).encode()
    response = await http._observe_ongoing_game(request)

    assert response.status == 200
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.GAME_OBSERVE
    assert operation.game_id == game_id
    assert operation.confirm_fresh is True
    assert gateway.requests[0].metadata.idempotency_key == "ongoing-observe-test"


async def test_mini_app_http_rejects_missing_origin_before_exposing_data() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    request = make_mocked_request(
        "GET",
        "/api/miniapp/routes/resolve?path=/tournaments",
        headers={"Cookie": "__Host-sitg_session=test-session"},
    )
    response = await http._headers(request, http._resolve_route)

    assert response.status == 403
    assert json.loads(response.text)["error"]["code"] == "origin_not_allowed"
    assert gateway.requests == []


async def test_tournament_selection_pushes_updated_context_to_telegram() -> None:
    gateway = FakeGateway()
    notifier = FakeSelectionNotifier()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
        selection_notifier=notifier,  # type: ignore[arg-type]
    )
    request = make_mocked_request(
        "POST",
        f"/api/miniapp/tournaments/{UUID(int=10)}/select",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "selection",
        },
        match_info={"tournament_id": str(UUID(int=10))},
    )
    request._read_bytes = json.dumps(  # type: ignore[attr-defined]
        {"mode": "manager", "expected_version": 7}
    ).encode()

    response = await http._select(request)

    assert response.status == 200
    assert notifier.notifications == [(42, {"selected": True})]
    await http.close()
    assert notifier.closed


@pytest.mark.parametrize("references", [FakeLaunchReferences, FakeManagementLaunchReferences])
async def test_manager_settings_route_resolves_an_actor_bound_launch_reference(references) -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
        launch_references=references(),
    )
    request = make_mocked_request(
        "GET",
        ("/api/miniapp/routes/resolve?path=/manager/tournaments/opaque-reference/settings"),
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )

    response = await http._resolve_route(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["resource"]["kind"] == "manager_settings"
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.TOURNAMENT_MANAGER_SETTINGS
    assert operation.tournament_id == UUID(int=10)


async def test_manager_author_search_is_name_filtered_and_reference_bound() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
        launch_references=FakeLaunchReferences(),  # type: ignore[arg-type]
    )
    request = make_mocked_request(
        "GET",
        "/api/miniapp/manager/tournaments/opaque-reference/authors?query=Ada",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
        match_info={"launch_ref": "opaque-reference"},
    )

    response = await http._search_manager_authors(request)

    assert response.status == 200
    assert json.loads(response.text)["items"][0]["display_name"] == "Ada Lovelace"
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.AUTHORS_SEARCH
    assert operation.query == "Ada"


@pytest.mark.parametrize("references", [FakeLaunchReferences, FakeManagementLaunchReferences])
@pytest.mark.parametrize("include_access", [None, "false"])
async def test_manager_management_route_is_actor_bound(references, include_access) -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
        launch_references=references(),
    )
    request = make_mocked_request(
        "GET",
        "/api/miniapp/routes/resolve?path=/manager/tournaments/opaque-reference/management"
        + (f"&include_player_access={include_access}" if include_access is not None else ""),
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )

    response = await http._resolve_route(request)

    assert response.status == 200
    assert json.loads(response.text)["resource"]["kind"] == "manager_management"
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.TOURNAMENT_MANAGER_MANAGEMENT
    assert operation.tournament_id == UUID(int=10)
    assert operation.include_player_access is (include_access is None)


async def test_manager_packet_access_uses_actor_bound_reference_and_read_policy():
    auth = FakeAuth()
    auth.authorize_request = AsyncMock(wraps=auth.authorize_request)
    gateway = FakeGateway()
    http = MiniAppHttpServer(auth, gateway, launch_references=FakeManagementLaunchReferences())
    request = make_mocked_request("GET", "/api/miniapp/manager/tournaments/ref/packets/id/access",
        match_info={"launch_ref": "opaque-reference", "assignment_id": str(UUID(int=20))},
        headers={"Origin": "https://mini.example.test",
                 "Cookie": "__Host-sitg_session=test-session"})
    match = await http.application.router.resolve(request)
    assert match.handler == http._get_packet_access
    response = await http._get_packet_access(request)
    assert response.status == 200
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.TOURNAMENT_PACKET_ACCESS_GET
    assert operation.tournament_id == UUID(int=10)
    assert operation.assignment_id == UUID(int=20)
    kwargs = auth.authorize_request.call_args.kwargs
    assert kwargs["method"] == "GET" and "csrf_token" not in kwargs


@pytest.mark.parametrize(("section", "include_suggestions"), [
    (None, False), ("", False), ("overview", False), ("settings", False), ("packets", False),
])
async def test_lobby_route_rechecks_reference_and_returns_backend_capabilities(
    section: str | None, include_suggestions: bool,
) -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
        launch_references=FakeLobbyLaunchReferences(),  # type: ignore[arg-type]
    )
    request = make_mocked_request(
        "GET",
        "/api/miniapp/routes/resolve?path=/lobbies/opaque-lobby"
        + (f"%3Fsection%3D{section}" if section is not None else ""),
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )

    response = await http._resolve_route(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["resource"]["kind"] == "lobby"
    assert payload["resource"]["available_actions"] == ["ready", "leave"]
    assert gateway.requests[0].operation.action == ActionCode.LOBBY_INFO
    assert gateway.requests[0].operation.include_packet_suggestions is include_suggestions


@pytest.mark.parametrize(
    "command, action",
    [
        ("packet-select", ActionCode.LOBBY_PACKET_SELECT),
        ("packet-remove", ActionCode.LOBBY_PACKET_REMOVE),
        ("settings", ActionCode.LOBBY_SETTINGS_UPDATE),
        ("kick", ActionCode.LOBBY_KICK),
        ("ready", ActionCode.LOBBY_READY_UPDATE),
        ("role", ActionCode.LOBBY_ROLE_UPDATE),
        ("leave", ActionCode.LOBBY_LEAVE),
        ("cancel", ActionCode.LOBBY_CANCEL),
        ("start", ActionCode.LOBBY_START),
        ("search-start", ActionCode.LOBBY_SEARCH_START),
        ("search-cancel", ActionCode.LOBBY_SEARCH_CANCEL),
    ],
)
async def test_lobby_mutation_does_not_reuse_write_authorization_for_read(command, action):
    gateway = FakeGateway()
    http = MiniAppHttpServer(FakeAuth(), gateway, launch_references=FakeLobbyLaunchReferences())
    request = make_mocked_request(
        "POST",
        f"/api/miniapp/lobbies/opaque-lobby/{command}",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "mutation-test",
        },
        match_info={"launch_ref": "opaque-lobby", "command": command},
    )
    body = {"expected_version": 3}
    if command == "settings":
        body["changes"] = {"theme_count": 2}
    elif command == "kick":
        body["player_id"] = str(UUID(int=30))
    elif command in {"packet-select", "packet-remove"}:
        body["packet_id"] = str(UUID(int=30))
    elif command == "ready":
        body["ready"] = True
    elif command == "role":
        body["role"] = "observer"
    request._read_bytes = json.dumps(body).encode()
    result = await http._mutate_lobby(request)
    assert result.status == 200
    assert json.loads(result.text)["selected"] is True
    assert [request.operation.action for request in gateway.requests] == [action]


@pytest.mark.parametrize("command", ["packet-select", "packet-remove"])
async def test_lobby_packet_mutation_forwards_snapshot_preference(command):
    gateway = FakeGateway()
    http = MiniAppHttpServer(FakeAuth(), gateway, launch_references=FakeLobbyLaunchReferences())
    request = make_mocked_request(
        "POST", f"/api/miniapp/lobbies/opaque-lobby/{command}",
        headers={"Origin": "https://mini.example.test",
                 "Cookie": "__Host-sitg_session=test-session", "X-CSRF-Token": "csrf",
                 "X-Idempotency-Key": "packet-toggle-test"},
        match_info={"launch_ref": "opaque-lobby", "command": command},
    )
    request._read_bytes = json.dumps({
        "expected_version": 3, "packet_id": str(UUID(int=30)), "include_snapshot": False,
    }).encode()
    result = await http._mutate_lobby(request)
    assert result.status == 200
    assert gateway.requests[0].operation.include_snapshot is False


async def test_admin_suspicion_ledger_route_resolves_and_supports_events_and_clear():
    gateway = FakeGateway()
    http = MiniAppHttpServer(FakeAuth(), gateway)
    request = make_mocked_request(
        "GET",
        "/api/miniapp/routes/resolve?path=/admin/suspicion",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )
    response = await http._resolve_route(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["resource"]["kind"] == "admin_suspicion_ledger"
    assert payload["resource"]["state"] == "ready"
    assert payload["resource"]["items"][0]["player_id"] == str(UUID(int=40))
    assert gateway.requests[0].operation.action == ActionCode.ADMIN_SUSPICION_LEDGER

    events_request = make_mocked_request(
        "GET",
        f"/api/miniapp/admin/suspicion/ledger/{UUID(int=40)}/events",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
        match_info={"player_id": str(UUID(int=40))},
    )
    response = await http._admin_suspicion_events(events_request)
    assert response.status == 200
    inspection = json.loads(response.text)
    assert inspection["player"]["suspicion"] == 3
    assert gateway.requests[-1].operation.action == ActionCode.ADMIN_SUSPICION_INSPECT

    clear_request = make_mocked_request(
        "POST",
        f"/api/miniapp/admin/suspicion/ledger/{UUID(int=40)}/clear",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "suspicion-clear-test",
        },
        match_info={"player_id": str(UUID(int=40))},
    )
    clear_request._read_bytes = json.dumps({"note": "reviewed"}).encode()
    response = await http._admin_suspicion_clear(clear_request)
    assert response.status == 200
    operation = gateway.requests[-1].operation
    assert operation.action == ActionCode.ADMIN_SUSPICION_CLEAR
    assert operation.player_id == UUID(int=40)
    assert operation.note == "reviewed"


async def test_author_link_window_resolves_own_requests_and_searches_authors() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    request = make_mocked_request(
        "GET",
        "/api/miniapp/routes/resolve?path=/authors/link",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )

    response = await http._resolve_route(request)

    assert response.status == 200
    payload = json.loads(response.text)
    assert payload["resource"]["kind"] == "author_links"
    assert payload["resource"]["state"] == "empty"
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.AUTHOR_LINK_MINE

    search_request = make_mocked_request(
        "GET",
        "/api/miniapp/authors?query=Ada&limit=5",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    )

    response = await http._search_authors(search_request)

    assert response.status == 200
    assert json.loads(response.text)["items"][0]["display_name"] == "Ada Lovelace"
    operation = gateway.requests[-1].operation
    assert operation.action == ActionCode.AUTHORS_SEARCH
    assert operation.query == "Ada"
    assert operation.limit == 5


@pytest.mark.parametrize(("path", "action", "kind"), [
    ("/authors", ActionCode.AUTHOR_CATALOGUE, "authors"),
    (f"/authors/{UUID(int=30)}", ActionCode.AUTHOR_PROFILE, "author_profile"),
])
async def test_public_author_routes_use_dedicated_projections(path, action, kind) -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(FakeAuth(), gateway)
    response = await http._resolve_route(make_mocked_request(
        "GET", f"/api/miniapp/routes/resolve?path={path}", headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        },
    ))
    assert response.status == 200
    assert json.loads(response.text)["resource"]["kind"] == kind
    assert gateway.requests[-1].operation.action == action
    if action == ActionCode.AUTHOR_PROFILE:
        assert gateway.requests[-1].operation.author_id == UUID(int=30)


async def test_author_link_request_submission_maps_write_operation() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    author_id = UUID(int=30)
    request = make_mocked_request(
        "POST",
        "/api/miniapp/authors/link",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "author-link-test",
        },
    )
    request._read_bytes = json.dumps(
        {"author_id": str(author_id), "note": "I am this author"}
    ).encode()

    response = await http._create_author_link(request)

    assert response.status == 200
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.AUTHOR_LINK_CREATE
    assert operation.author_id == author_id
    assert operation.note == "I am this author"
    assert gateway.requests[0].metadata.idempotency_key == "author-link-test"


@pytest.mark.parametrize(("command", "approve"), [("approve", True), ("reject", False)])
async def test_admin_link_request_decisions_map_write_operation(
    command: str, approve: bool
) -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    request_id = UUID(int=50)
    request = make_mocked_request(
        "POST",
        f"/api/miniapp/admin/management/link_requests/{request_id}/{command}",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": f"link-request-{command}",
        },
        match_info={
            "section": "link_requests",
            "resource_id": str(request_id),
            "command": command,
        },
    )
    request._read_bytes = b"{}"

    response = await http._admin_management_action(request)

    assert response.status == 200
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.AUTHOR_LINK_ADMIN_DECIDE
    assert operation.request_id == request_id
    assert operation.approve is approve
    assert operation.expected_status == "pending"
    assert gateway.requests[0].metadata.idempotency_key == f"link-request-{command}"


async def test_admin_author_merge_maps_confirmed_write_operation() -> None:
    gateway = FakeGateway()
    http = MiniAppHttpServer(
        FakeAuth(),  # type: ignore[arg-type]
        gateway,  # type: ignore[arg-type]
    )
    author_id, merge_author_id = UUID(int=30), UUID(int=31)
    request = make_mocked_request(
        "POST",
        f"/api/miniapp/admin/management/authors/{author_id}/merge",
        headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
            "Content-Type": "application/json",
            "X-CSRF-Token": "csrf",
            "X-Idempotency-Key": "author-merge-test",
        },
        match_info={
            "section": "authors",
            "resource_id": str(author_id),
            "command": "merge",
        },
    )
    request._read_bytes = json.dumps(
        {"merge_author_id": str(merge_author_id), "confirm": True}
    ).encode()

    response = await http._admin_management_action(request)

    assert response.status == 200
    operation = gateway.requests[0].operation
    assert operation.action == ActionCode.ADMIN_AUTHOR_MERGE
    assert operation.author_id == author_id
    assert operation.merge_author_id == merge_author_id
    assert operation.confirm is True
    assert gateway.requests[0].metadata.idempotency_key == "author-merge-test"


@pytest.mark.parametrize("command,action,values", [
    ("update", ActionCode.ADMIN_AUTHOR_UPDATE, {
        "display_name": "Ada Lovelace", "first_name": "Ada", "surname": "Lovelace",
    }),
    ("split", ActionCode.ADMIN_AUTHOR_SPLIT, {"recipient_index": 1, "confirm": True}),
])
async def test_admin_author_edit_and_split_map_versioned_operations(command, action, values):
    gateway = FakeGateway()
    http = MiniAppHttpServer(FakeAuth(), gateway)
    author_id = UUID(int=40)
    request = make_mocked_request(
        "POST", f"/api/miniapp/admin/management/authors/{author_id}/{command}",
        headers={"Origin": "https://mini.example.test",
                 "Cookie": "__Host-sitg_session=test-session",
                 "Content-Type": "application/json", "X-CSRF-Token": "csrf",
                 "X-Idempotency-Key": f"author-{command}"},
        match_info={"section": "authors", "resource_id": str(author_id), "command": command},
    )
    request._read_bytes = json.dumps({**values, "expected_version": "a" * 64}).encode()
    response = await http._admin_management_action(request)
    assert response.status == 200
    operation = gateway.requests[0].operation
    assert operation.action == action and operation.author_id == author_id
    assert operation.expected_version == "a" * 64
    for name, value in values.items():
        assert getattr(operation, name) == value
