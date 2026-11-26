from __future__ import annotations

import base64
import hmac
import logging
import re
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Protocol
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID, uuid4

from aiohttp import web
from pydantic import ValidationError

from sitg_bot.application.adapters import MiniAppGatewayAdapter
from sitg_bot.application.contracts import (
    ActionCode,
    AdminAIPlayersOperation,
    AdminAIReadOperation,
    AdminAIResetOperation,
    AdminAITierOperation,
    AdminAIUpdateOperation,
    AdminAuthorLinkOperation,
    AdminAuthorMergeOperation,
    AdminAuthorSplitOperation,
    AdminAuthorUpdateOperation,
    AdminManagementListOperation,
    AdminPacketAccessOperation,
    AdminPacketListOperation,
    AdminSuspicionClearOperation,
    AdminSuspicionInspectOperation,
    AdminSuspicionLedgerOperation,
    AdminTournamentModerateOperation,
    AdminTournamentRatingWeightOperation,
    AnalysisStatusOperation,
    AuthorCatalogueOperation,
    AuthorLinkAdminDecideOperation,
    AuthorLinkCreateOperation,
    AuthorLinkMineOperation,
    AuthorProfileOperation,
    AuthorsSearchOperation,
    BestBuzzPreviewOperation,
    GameObserveOperation,
    GatewayOperation,
    GatewayResponse,
    KnowledgeAnkiClassifyOperation,
    KnowledgeAnkiExportOperation,
    KnowledgeAnkiImportOperation,
    KnowledgeDeleteOperation,
    KnowledgeDissectionsOperation,
    KnowledgeFactOperation,
    KnowledgeFactsOperation,
    KnowledgeImageOperation,
    KnowledgeImageUploadOperation,
    KnowledgeImportDecideOperation,
    KnowledgeImportDetailOperation,
    KnowledgeImportsOperation,
    KnowledgeSaveOperation,
    KnowledgeSharingOperation,
    KnowledgeTagOperation,
    KnowledgeThemePreviewOperation,
    KnowledgeThemesOperation,
    LibraryAccessOperation,
    LibraryListOperation,
    LobbyEventsOperation,
    LobbyInfoOperation,
    LobbyJoinOperation,
    LobbyKickOperation,
    LobbyPacketOperation,
    LobbyReadyUpdateOperation,
    LobbyRoleUpdateOperation,
    LobbySettingsUpdateOperation,
    LobbySimpleMutationOperation,
    NavigationTournamentSetOperation,
    OngoingListOperation,
    PacketAnalysisOperation,
    PacketBlockOperation,
    PacketDraftAuthorCreateOperation,
    PacketDraftDecisionOperation,
    PacketDraftGetOperation,
    PacketDraftUpdateOperation,
    PacketExistingAddOperation,
    PacketExistingPreviewOperation,
    PacketManagementActionOperation,
    PacketManagementGetOperation,
    PacketManagementUpdateOperation,
    PlayerBanOperation,
    PlayerGameResultsOperation,
    PlayerListOperation,
    PlayerProfileOperation,
    PlayerUnbanOperation,
    TournamentAuthorCreateOperation,
    TournamentChatGameTimeOperation,
    TournamentChatInfoOperation,
    TournamentClassicUpdateOperation,
    TournamentCompleteOperation,
    TournamentFinalizeOperation,
    TournamentInfoOperation,
    TournamentListOperation,
    TournamentManagerManagementOperation,
    TournamentManagerSettingsOperation,
    TournamentManagerSettingsUpdateOperation,
    TournamentPacketAccessGetOperation,
    TournamentPacketAccessUpdateOperation,
    TournamentPacketListOperation,
    TournamentProfileOperation,
    TournamentRegisterOperation,
    TournamentRegistrationDecideOperation,
    TournamentRegistrationOverrideOperation,
    TournamentStartOperation,
    TournamentSubscriptionsUpdateOperation,
    TrainingAccessOperation,
    TrainingActOperation,
    TrainingCurrentOperation,
    TrainingDraftDecideOperation,
    TrainingEntitlementsOperation,
    TrainingHistoryDetailOperation,
    TrainingHistoryListOperation,
    TrainingLobbyOperation,
    TrainingPacketListOperation,
    TrainingRetireOperation,
    TrainingStartOperation,
    TrainingUploadOperation,
    TrainingViewOperation,
)
from sitg_bot.application.gateway import ApplicationGateway
from sitg_bot.bot.miniapps.links import knowledge_import_bot_url
from sitg_bot.services.launch_references import LaunchReferenceService
from sitg_bot.services.miniapp_auth import (
    MiniAppAuthenticationError,
    MiniAppAuthService,
    MiniAppCsrfError,
    MiniAppOriginError,
    MiniAppSessionContext,
    MiniAppSessionCredentials,
    PublicBrowserContext,
)

SESSION_COOKIE = "__Host-sitg_session"
LOGGER = logging.getLogger(__name__)


class TournamentSelectionNotifier(Protocol):
    async def notify_selected(
        self, telegram_user_id: int, navigation_payload: Mapping[str, object]
    ) -> None: ...

    async def lobby_invitation_url(self, invitation_code: str) -> str: ...

    async def bot_username(self) -> str: ...

    async def close(self) -> None: ...


class MiniAppHttpServer:
    """Same-origin HTTP boundary for the authenticated tournament Mini App."""

    def __init__(
        self,
        auth: MiniAppAuthService,
        gateway: ApplicationGateway,
        *,
        host: str = "127.0.0.1",
        port: int = 8080,
        client_version: str = "0.1.0",
        web_dist: Path | None = None,
        launch_references: LaunchReferenceService | None = None,
        selection_notifier: TournamentSelectionNotifier | None = None,
        website_origins: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        if not 0 <= port <= 65535:
            raise ValueError("Mini App HTTP port is invalid")
        self.auth = auth
        self.website_origins = frozenset(
            MiniAppAuthService.normalize_origin(origin) for origin in website_origins
        )
        if not self.website_origins <= auth.security_policy.allowed_origins:
            raise ValueError("Website origins must be included in the HTTP auth policy")
        self.gateway = MiniAppGatewayAdapter(gateway, client_version=client_version)
        self.host = host
        self.port = port
        self.web_dist = web_dist.resolve() if web_dist is not None else None
        self.launch_references = launch_references
        self.selection_notifier = selection_notifier
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    @property
    def application(self) -> web.Application:
        app = web.Application(client_max_size=6 * 1024 * 1024, middlewares=[self._headers])
        app.router.add_route("OPTIONS", "/api/{path:.*}", self._options)
        app.router.add_post("/api/miniapp/session", self._create_session)
        app.router.add_post("/api/miniapp/session/refresh", self._refresh_session)
        app.router.add_post("/api/website/session", self._resume_website_session)
        app.router.add_post("/api/website/logout", self._website_logout)
        app.router.add_get("/auth/telegram", self._website_login)
        app.router.add_get("/auth/telegram/callback", self._website_login_callback)
        app.router.add_get("/auth/bot", self._website_bot)
        app.router.add_get("/api/miniapp/routes/resolve", self._resolve_route)
        app.router.add_get("/api/miniapp/authors", self._search_authors)
        app.router.add_post("/api/miniapp/authors/link", self._create_author_link)
        app.router.add_post("/api/miniapp/library/{version_id}/{command}", self._library_access)
        app.router.add_get("/api/miniapp/training/packets", self._training_packets)
        app.router.add_get("/api/miniapp/training/history", self._training_history_list)
        app.router.add_get(
            "/api/miniapp/training/history/{session_id}", self._training_history_detail
        )
        app.router.add_get("/api/miniapp/knowledge/facts", self._knowledge_facts)
        app.router.add_get("/api/miniapp/knowledge/facts/{fact_id}", self._knowledge_fact)
        app.router.add_get("/api/miniapp/knowledge/images/{image_id}", self._knowledge_image)
        app.router.add_get("/api/miniapp/knowledge/sharing", self._knowledge_sharing)
        app.router.add_get("/api/miniapp/knowledge/tags", self._knowledge_tags)
        app.router.add_get("/api/miniapp/knowledge/dissections", self._knowledge_dissections)
        app.router.add_get("/api/miniapp/knowledge/themes", self._knowledge_themes)
        app.router.add_get("/api/miniapp/knowledge/best_buzz_preview", self._best_buzz_preview)
        app.router.add_get("/api/miniapp/knowledge/imports", self._knowledge_imports)
        app.router.add_get("/api/miniapp/knowledge/anki_export", self._knowledge_anki_export)
        app.router.add_get(
            "/api/miniapp/knowledge/imports/{import_id}", self._knowledge_import_detail
        )
        app.router.add_post("/api/miniapp/knowledge/{command}", self._knowledge_mutation)
        app.router.add_get("/api/miniapp/training/entitlements", self._training_entitlements)
        app.router.add_get("/api/miniapp/training/analysis", self._analysis_status)
        app.router.add_get("/api/miniapp/training/current", self._training_current)
        app.router.add_get("/api/miniapp/training/sessions/{session_id}", self._training_view)
        app.router.add_post("/api/miniapp/training/{command}", self._training_mutation)
        app.router.add_get("/api/miniapp/tournaments/{tournament_id}", self._tournament_info)
        app.router.add_get("/api/miniapp/players/{player_id}", self._player_profile)
        app.router.add_get(
            "/api/miniapp/players/{player_id}/games/{game_id}",
            self._player_game,
        )
        app.router.add_post(
            "/api/miniapp/tournaments/{tournament_id}/register",
            self._register,
        )
        app.router.add_post(
            "/api/miniapp/tournaments/{tournament_id}/packets/{packet_id}/{command}",
            self._packet_block,
        )
        app.router.add_get(
            "/api/miniapp/tournaments/{tournament_id}/packets", self._tournament_packet_page,
        )
        app.router.add_get(
            "/api/miniapp/lobbies/{launch_ref}/packets", self._lobby_packet_page,
        )
        app.router.add_post(
            "/api/miniapp/chats/{chat_id}/game-time",
            self._set_chat_game_time,
        )
        app.router.add_get(
            "/api/miniapp/lobbies/{launch_ref}/events",
            self._lobby_events,
        )
        app.router.add_post(
            "/api/miniapp/tournaments/{tournament_id}/select",
            self._select,
        )
        app.router.add_post(
            "/api/miniapp/lobbies/{launch_ref}/{command}",
            self._mutate_lobby,
        )
        app.router.add_post(
            "/api/miniapp/ongoing/lobbies/join",
            self._join_ongoing_lobby,
        )
        app.router.add_post(
            "/api/miniapp/ongoing/games/{game_id}/observe",
            self._observe_ongoing_game,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/settings",
            self._update_manager_settings,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/classic",
            self._update_classic,
        )
        app.router.add_get(
            "/api/miniapp/manager/tournaments/{launch_ref}/authors",
            self._search_manager_authors,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/authors",
            self._create_manager_author,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/finalize",
            self._finalize_tournament,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/registration-availability",
            self._set_registration_availability,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/registrations/{player_id}",
            self._decide_registration,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/packet-access",
            self._set_packet_access,
        )
        app.router.add_get(
            "/api/miniapp/manager/tournaments/{launch_ref}/packets/{assignment_id}/access",
            self._get_packet_access,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/subscriptions",
            self._update_subscriptions,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/complete",
            self._complete_tournament,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/start",
            self._start_tournament,
        )
        app.router.add_get("/api/miniapp/manager/packets/{launch_ref}", self._packet_draft)
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/existing-packets/{command}",
            self._existing_packet,
        )
        app.router.add_get(
            "/api/miniapp/manager/tournaments/{launch_ref}/packets/{assignment_id}",
            self._management_packet,
        )
        app.router.add_post(
            "/api/miniapp/manager/tournaments/{launch_ref}/packets/{assignment_id}/{command}",
            self._management_packet,
        )
        app.router.add_post("/api/miniapp/manager/packets/{launch_ref}", self._update_packet_draft)
        app.router.add_get(
            "/api/miniapp/manager/packets/{launch_ref}/authors", self._search_packet_authors
        )
        app.router.add_post(
            "/api/miniapp/manager/packets/{launch_ref}/authors", self._create_packet_author
        )
        app.router.add_post(
            "/api/miniapp/manager/packets/{launch_ref}/{decision}",
            self._decide_packet_draft,
        )
        app.router.add_get(
            "/api/miniapp/admin/suspicion/ledger", self._admin_suspicion_ledger
        )
        for command in ("settings", "players", "provider"):
            app.router.add_get("/api/miniapp/admin/ai/" + command, self._admin_ai_query)
        for command in ("settings", "tier", "reset"):
            app.router.add_post("/api/miniapp/admin/ai/" + command, self._admin_ai_mutation)
        app.router.add_get(
            "/api/miniapp/admin/management/packets", self._admin_packet_page
        )
        app.router.add_post(
            "/api/miniapp/admin/management/{section}/{resource_id}/{command}",
            self._admin_management_action,
        )
        app.router.add_get(
            "/api/miniapp/admin/suspicion/ledger/{player_id}/events",
            self._admin_suspicion_events,
        )
        app.router.add_post(
            "/api/miniapp/admin/suspicion/ledger/{player_id}/clear",
            self._admin_suspicion_clear,
        )
        if self.web_dist is not None:
            app.router.add_get("/{path:.*}", self._static)
        return app

    async def start(self) -> None:
        if self._runner is not None:
            return
        self._runner = web.AppRunner(self.application, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None
        if self.selection_notifier is not None:
            await self.selection_notifier.close()

    @web.middleware
    async def _headers(
        self, request: web.Request, handler: web.RequestHandler
    ) -> web.StreamResponse:
        security_headers: dict[str, str] = {}
        try:
            if request.path.startswith("/api/"):
                security_headers = self.auth.security_policy.response_headers(self._origin(request))
            if request.path.startswith("/auth/"):
                self._website_origin(request)
            if request.path.startswith("/api/website/"):
                origin = MiniAppAuthService.normalize_origin(self._origin(request))
                if origin not in self.website_origins:
                    raise MiniAppOriginError("Website origin is not allowed")
            response = await handler(request)
        except MiniAppOriginError:
            response = self._error_response("origin_not_allowed", 403)
        except (MiniAppAuthenticationError, MiniAppCsrfError) as error:
            response = self._error_response(
                "authentication_required"
                if isinstance(error, MiniAppAuthenticationError)
                else "forbidden",
                401 if isinstance(error, MiniAppAuthenticationError) else 403,
            )
        except (ValidationError, ValueError, TypeError):
            response = self._error_response("validation_failed", 400)
        except PermissionError:
            response = self._error_response("forbidden", 403)
        except LookupError:
            response = self._error_response("not_found", 404)
        except web.HTTPException:
            raise
        except Exception:
            LOGGER.exception("Unhandled Mini App HTTP request path=%s", request.path)
            response = self._error_response("internal_error", 500)
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers.update(security_headers)
        else:
            response.headers["Content-Security-Policy"] = (
                self.auth.security_policy.content_security_policy
            )
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    async def _options(self, request: web.Request) -> web.Response:
        self.auth.security_policy.response_headers(self._origin(request))
        return web.Response(status=204)

    async def _resume_website_session(self, request: web.Request) -> web.Response:
        # This bootstrap returns a CSRF token, so require an explicit trusted Origin and JSON.
        origin = request.headers.get("Origin", "")
        self.auth.security_policy.response_headers(origin)
        if request.content_type != "application/json":
            raise MiniAppCsrfError("JSON is required")
        await self._json_body(request)
        token = self._session_token(request)
        try:
            credentials = await self.auth.resume_website_session(token, origin=origin)
        except MiniAppAuthenticationError:
            response = self._error_response("authentication_required", 401)
            response.del_cookie(
                SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="Strict"
            )
            return response
        viewer = await self.auth.website_viewer(token, origin=origin)
        return web.json_response({**self._session_payload(credentials), "viewer": viewer})

    async def _website_logout(self, request: web.Request) -> web.Response:
        await self.auth.logout_website_session(
            self._session_token(request), origin=self._origin(request),
            csrf_token=request.headers.get("X-CSRF-Token"),
            idempotency_key=request.headers.get("X-Idempotency-Key"),
            content_type=request.content_type,
        )
        response = web.json_response({"ok": True})
        response.del_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="Strict")
        return response

    def _website_origin(self, request: web.Request) -> str:
        for allowed in self.website_origins:
            if urlsplit(allowed).netloc.casefold() == request.host.casefold():
                return allowed
        raise MiniAppOriginError("Unknown website host")

    async def _website_bot(self, request: web.Request) -> web.Response:
        if self.selection_notifier is None:
            raise LookupError("Telegram bot is unavailable")
        username = await self.selection_notifier.bot_username()
        return web.Response(status=302, headers={
            "Location": f"https://t.me/{username}", "Cache-Control": "no-store"
        })

    async def _website_login(self, request: web.Request) -> web.Response:
        origin = self._website_origin(request)
        if self.selection_notifier is None:
            raise LookupError("Telegram login is unavailable")
        username = await self.selection_notifier.bot_username()
        if not re.fullmatch(r"[A-Za-z0-9_]+", username):
            raise ValueError("Invalid bot username")
        state = secrets.token_urlsafe(32)
        callback = f"{origin}/auth/telegram/callback?{urlencode({'state': state})}"
        response = web.Response(
            text=(
                '<!doctype html><html lang="en"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Sign in · SITG</title><body><main><h1>SITG</h1>'
                '<p>Sign in with Telegram / Войти через Telegram</p>'
                '<script async src="https://telegram.org/js/telegram-widget.js?22" '
                f'data-telegram-login="{escape(username)}" data-size="large" '
                f'data-auth-url="{escape(callback, quote=True)}" data-request-access="write">'
                '</script><p><a href="/tournaments">Back / Назад</a></p></main></body></html>'
            ),
            content_type="text/html", headers={"Cache-Control": "no-store"},
        )
        response.set_cookie(
            "__Host-sitg_login", state, max_age=300, path="/", secure=True,
            httponly=True, samesite="Lax",
        )
        return response

    async def _website_login_callback(self, request: web.Request) -> web.Response:
        origin = self._website_origin(request)
        state = request.query.get("state", "")
        cookie = request.cookies.get("__Host-sitg_login", "")
        if not state or not cookie or not hmac.compare_digest(state, cookie):
            raise MiniAppAuthenticationError("Login state does not match this browser")
        if any(len(request.query.getall(key)) != 1 for key in request.query):
            raise MiniAppAuthenticationError("Duplicate login fields")
        credentials = await self.auth.create_website_session(
            {key: value for key, value in request.query.items() if key != "state"}, origin=origin
        )
        response = web.Response(status=303, headers={
            "Location": "/tournaments", "Cache-Control": "no-store"
        })
        self._set_session_cookie(response, credentials, origin=origin)
        response.del_cookie(
            "__Host-sitg_login", path="/", secure=True, httponly=True, samesite="Lax"
        )
        return response

    async def _create_session(self, request: web.Request) -> web.Response:
        if MiniAppAuthService.normalize_origin(self._origin(request)) in self.website_origins:
            raise MiniAppOriginError("Mini App authentication requires a Mini App origin")
        body = await self._json_body(request)
        init_data = body.get("init_data")
        if not isinstance(init_data, str):
            raise ValueError("init_data is required")
        credentials = await self.auth.create_session(init_data, origin=self._origin(request))
        response = web.json_response(self._session_payload(credentials))
        self._set_session_cookie(response, credentials, origin=self._origin(request))
        return response

    async def _refresh_session(self, request: web.Request) -> web.Response:
        credentials = await self.auth.refresh_session(
            self._session_token(request),
            origin=self._origin(request),
            csrf_token=request.headers.get("X-CSRF-Token"),
            idempotency_key=request.headers.get("X-Idempotency-Key"),
            content_type=request.content_type,
        )
        response = web.json_response(self._session_payload(credentials))
        self._set_session_cookie(response, credentials, origin=self._origin(request))
        return response

    async def _resolve_route(self, request: web.Request) -> web.Response:
        requested_path = request.query.get("path", "")
        parsed = urlsplit(requested_path)
        if parsed.scheme or parsed.netloc:
            return self._route_not_found()
        normalized_path = parsed.path.rstrip("/")
        if normalized_path == "/knowledge":
            session, result = await self._query(
                request,
                KnowledgeFactsOperation(
                    action=ActionCode.KNOWLEDGE_FACTS,
                ),
            )
            if not result.ok:
                return self._gateway_response(result)
            _, sharing = await self._query(
                request, KnowledgeSharingOperation(action=ActionCode.KNOWLEDGE_SHARING)
            )
            sharing = await self._knowledge_link_urls(sharing)
            _, dissections = await self._query(
                request, KnowledgeDissectionsOperation(action=ActionCode.KNOWLEDGE_DISSECTIONS)
            )
            for part in (sharing, dissections):
                if not part.ok:
                    return self._gateway_response(part)
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "knowledge",
                        "state": "ready",
                        "player_id": (
                            str(session.principal.player_id)
                            if session.principal.player_id is not None else None
                        ),
                        "facts": result.data,
                        "sharing": sharing.data,
                        "dissection": {
                            "requests": dissections.data["items"],
                            "packets": [],
                            "next_cursor": None,
                        },
                    },
                }
            )
        if normalized_path == "/training":
            session, result = await self._query(
                request, TrainingCurrentOperation(action=ActionCode.TRAINING_CURRENT),
            )
            if not result.ok:
                return self._gateway_response(result)
            return web.json_response({
                "locale": session.preferred_locale, "authorization": {"allowed": True},
                "resource": {"kind": "training", "state": "ready", **result.data},
            })
        if normalized_path == "/training/history":
            query = parse_qs(parsed.query)
            session, result = await self._query(
                request,
                TrainingHistoryListOperation.model_validate({
                    "action": ActionCode.TRAINING_HISTORY,
                    "cursor": query.get("cursor", [None])[-1],
                    "limit": query.get("limit", ["25"])[-1],
                }),
            )
            if not result.ok:
                return self._gateway_response(result)
            return web.json_response({
                "locale": session.preferred_locale, "authorization": {"allowed": True},
                "resource": {
                    "kind": "training_history",
                    "state": "ready" if result.data["items"] else "empty",
                    **result.data,
                },
            })
        history_match = re.fullmatch(
            r"/training/history/([0-9a-fA-F-]{36})", normalized_path
        )
        if history_match:
            query = parse_qs(parsed.query)
            session, result = await self._query(
                request,
                TrainingHistoryDetailOperation(
                    action=ActionCode.TRAINING_HISTORY_DETAIL,
                    session_id=UUID(history_match.group(1)),
                    cursor=query.get("cursor", [None])[-1],
                    limit=int(query.get("limit", ["25"])[-1]),
                ),
            )
            if not result.ok:
                return self._gateway_response(result)
            return web.json_response({
                "locale": session.preferred_locale, "authorization": {"allowed": True},
                "resource": {
                    "kind": "training_history_detail",
                    "state": "ready" if result.data["rows"] else "empty",
                    **result.data,
                },
            })
        if normalized_path == "/players":
            query = parse_qs(parsed.query)
            operation = PlayerListOperation.model_validate({
                "action": ActionCode.PLAYER_LIST,
                "ruleset_key": query.get("ruleset", [None])[-1],
                **{key: values[-1] for key, values in query.items()
                   if key in {"search", "order", "offset", "limit"}},
            })
            session, result = await self._query(request, operation)
            if not result.ok:
                return self._gateway_response(result)
            return web.json_response({
                "locale": session.preferred_locale,
                "authorization": {"allowed": True},
                "resource": {"kind": "players", "state": "ready", **result.data},
            })
        if normalized_path == "/library" or re.fullmatch(
            r"/library/[0-9a-fA-F-]{36}", normalized_path
        ):
            session, result = await self._query(
                request, LibraryListOperation(action=ActionCode.LIBRARY_LIST)
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            return web.json_response({
                "locale": session.preferred_locale, "authorization": {"allowed": True},
                "resource": {"kind": "library", "state": "ready", **result.data},
            })
        if normalized_path == "/ongoing":
            session, result = await self._query(
                request, OngoingListOperation(action=ActionCode.ONGOING_LIST)
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "ongoing",
                        "state": (
                            "ready"
                            if result.data.get("lobbies") or result.data.get("games")
                            else "empty"
                        ),
                        "lobbies": result.data.get("lobbies") or [],
                        "games": result.data.get("games") or [],
                    },
                }
            )
        player_game_match = re.fullmatch(
            r"/players/([0-9a-fA-F-]{36})/games/([0-9a-fA-F-]{36})", normalized_path
        )
        player_match = re.fullmatch(r"/players/([0-9a-fA-F-]{36})", normalized_path)
        tournament_profile_match = re.fullmatch(
            r"/tournaments/([0-9a-fA-F-]{36})", normalized_path
        )
        tournament_packets_match = re.fullmatch(
            r"/tournaments/([0-9a-fA-F-]{36})/packets", normalized_path
        )
        chat_schedule_match = re.fullmatch(
            r"/chats/([0-9a-fA-F-]{36})/schedule", normalized_path
        )
        manager_match = re.fullmatch(
            r"/manager/tournaments/([A-Za-z0-9_-]+)/settings", normalized_path
        )
        author_match = re.fullmatch(r"/authors/([0-9a-fA-F-]{36})", normalized_path)
        if normalized_path == "/authors" or author_match:
            author_operation = (
                AuthorProfileOperation(
                    action=ActionCode.AUTHOR_PROFILE, author_id=UUID(author_match[1])
                ) if author_match else AuthorCatalogueOperation(action=ActionCode.AUTHOR_CATALOGUE)
            )
            session, result = await self._query(request, author_operation)
            if not result.ok:
                return self._gateway_response(result)
            return web.json_response({
                "locale": session.preferred_locale, "authorization": {"allowed": True},
                "resource": result.data,
            })
        if normalized_path == "/authors/link":
            session, result = await self._query(
                request,
                AuthorLinkMineOperation(action=ActionCode.AUTHOR_LINK_MINE, limit=50),
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "author_links",
                        "state": "ready" if result.data.get("items") else "empty",
                        **result.data,
                    },
                }
            )
        if normalized_path == "/admin/management":
            operation = AdminManagementListOperation.model_validate({
                "action": ActionCode.ADMIN_MANAGEMENT_LIST,
                "section": parse_qs(parsed.query).get("section", ["tournaments"])[0],
                "include_items": request.query.get("include_items", "true"),
            })
            session, result = await self._query(request, operation)
            if not result.ok:
                return self._gateway_response(result)
            return web.json_response({
                "locale": session.preferred_locale, "authorization": {"allowed": True},
                "resource": result.data,
            })
        if normalized_path == "/admin/suspicion":
            session, result = await self._query(
                request, AdminSuspicionLedgerOperation(action=ActionCode.ADMIN_SUSPICION_LEDGER)
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            items = result.data.get("items", [])
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "admin_suspicion_ledger",
                        "state": "ready" if items else "empty",
                        **result.data,
                    },
                }
            )
        management_match = re.fullmatch(
            r"/manager/tournaments/([A-Za-z0-9_-]+)/management", normalized_path
        )
        packet_match = re.fullmatch(r"/manager/packets/([A-Za-z0-9_-]+)/edit", normalized_path)
        lobby_match = re.fullmatch(r"/lobbies/([A-Za-z0-9_-]+)", normalized_path)
        if tournament_packets_match is not None:
            session, result = await self._query(
                request,
                TournamentPacketListOperation(
                    action=ActionCode.TOURNAMENT_PACKET_LIST,
                    tournament_id=UUID(tournament_packets_match.group(1)),
                    include_items=False,
                ),
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            items = result.data.get("items", [])
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "tournament_packets",
                        "state": "ready" if items else "empty",
                        **result.data,
                    },
                }
            )
        if player_game_match is not None:
            session, result = await self._query(
                request,
                PlayerGameResultsOperation(
                    action=ActionCode.PLAYER_GAME_RESULTS,
                    player_id=UUID(player_game_match.group(1)),
                    game_id=UUID(player_game_match.group(2)),
                ),
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "player_game",
                        "state": "ready",
                        **result.data,
                    },
                }
            )
        if tournament_profile_match is not None:
            session, result = await self._query(
                request,
                TournamentProfileOperation(
                    action=ActionCode.TOURNAMENT_PROFILE,
                    tournament_id=UUID(tournament_profile_match.group(1)),
                ),
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            data = dict(result.data)
            general = dict(data.get("general") or {})
            link = general.get("registration_link")
            if isinstance(link, dict) and self.selection_notifier is not None:
                try:
                    username = await self.selection_notifier.bot_username()
                    if re.fullmatch(r"[A-Za-z0-9_]+", username):
                        general["registration_link"] = {
                            **link,
                            "url": (
                                f"https://t.me/{username}?start={link['reference']}"
                            ),
                        }
                        data["general"] = general
                except Exception:
                    LOGGER.exception(
                        "Failed to resolve the registration link bot identity"
                    )
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "tournament_profile",
                        "state": "ready",
                        **data,
                    },
                }
            )
        if chat_schedule_match is not None:
            session, result = await self._query(
                request,
                TournamentChatInfoOperation(
                    action=ActionCode.TOURNAMENT_CHAT_INFO,
                    chat_id=UUID(chat_schedule_match.group(1)),
                ),
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "tournament_chat",
                        "state": "ready",
                        **result.data,
                    },
                }
            )
        if player_match is not None:
            raw_query = parse_qs(parsed.query, keep_blank_values=False)
            query = {key: values[-1] for key, values in raw_query.items() if values}
            session, result = await self._query(
                request,
                PlayerProfileOperation(
                    action=ActionCode.PLAYER_PROFILE,
                    player_id=UUID(player_match.group(1)),
                    ruleset_key=query.get("ruleset") or None,
                ),
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "player_profile",
                        "state": "ready",
                        **result.data,
                    },
                }
            )
        if packet_match is not None:
            session, draft_id = await self._resolve_packet_reference(
                request, packet_match.group(1), action=ActionCode.PACKET_DRAFT_GET
            )
            result = await self.gateway.execute(
                session,
                PacketDraftGetOperation(action=ActionCode.PACKET_DRAFT_GET, draft_id=draft_id),
                correlation_id=self._correlation_id(request),
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "packet_draft",
                        "state": "ready",
                        **result.data,
                    },
                }
            )
        if lobby_match is not None:
            session, lobby_id = await self._resolve_lobby_reference(
                request, lobby_match.group(1), action=ActionCode.LOBBY_INFO
            )
            result = await self.gateway.execute(
                session,
                LobbyInfoOperation(
                    action=ActionCode.LOBBY_INFO,
                    lobby_id=lobby_id,
                    include_packet_suggestions=False,
                ),
                correlation_id=self._correlation_id(request),
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            invitation_url = None
            if self.selection_notifier is not None:
                try:
                    invitation_url = await self.selection_notifier.lobby_invitation_url(
                        str(result.data["invitation_code"])
                    )
                except Exception:
                    LOGGER.exception("Failed to resolve the lobby invitation bot identity")
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "lobby",
                        "invitation_url": invitation_url,
                        "state": "ready" if result.data.get("status") == "assembling" else "empty",
                        **result.data,
                    },
                }
            )
        if manager_match is not None:
            session, tournament_id = await self._resolve_manager_reference(
                request,
                manager_match.group(1),
                action=ActionCode.TOURNAMENT_MANAGER_SETTINGS,
            )
            operation = TournamentManagerSettingsOperation(
                action=ActionCode.TOURNAMENT_MANAGER_SETTINGS,
                tournament_id=tournament_id,
            )
            result = await self.gateway.execute(
                session, operation, correlation_id=self._correlation_id(request)
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "manager_settings",
                        "state": "ready",
                        **result.data,
                    },
                }
            )
        if management_match is not None:
            session, tournament_id = await self._resolve_manager_reference(
                request,
                management_match.group(1),
                action=ActionCode.TOURNAMENT_MANAGER_MANAGEMENT,
                expected_routes={"manager_management"},
            )
            result = await self.gateway.execute(
                session,
                TournamentManagerManagementOperation(
                    action=ActionCode.TOURNAMENT_MANAGER_MANAGEMENT,
                    tournament_id=tournament_id,
                    include_player_access=request.query.get("include_player_access", "true"),
                ),
                correlation_id=self._correlation_id(request),
            )
            if not result.ok:
                return self._gateway_response(result)
            assert isinstance(result.data, dict)
            return web.json_response(
                {
                    "locale": session.preferred_locale,
                    "authorization": {"allowed": True},
                    "resource": {
                        "kind": "manager_management",
                        "state": "ready",
                        **result.data,
                    },
                }
            )
        if normalized_path != "/tournaments":
            return self._route_not_found()
        raw_query = parse_qs(parsed.query, keep_blank_values=False)
        query = {key: values[-1] for key, values in raw_query.items() if values}
        operation = TournamentListOperation.model_validate(
            {
                "action": ActionCode.TOURNAMENT_LIST,
                "role": query.get("role", "player"),
                "include_managed_public": query.get("include_managed_public", "false"),
                "phase": query.get("phase"),
                "relationship": query.get("relationship"),
                "registration": query.get("registration"),
                "type_key": query.get("type"),
                "ruleset_key": query.get("ruleset"),
                "language": query.get("language"),
                "search": query.get("search", ""),
                "order": query.get("order", "starts_asc"),
                "cursor": query.get("cursor"),
                "limit": query.get("limit", 20),
            }
        )
        session, result = await self._query(request, operation)
        if not result.ok:
            return self._gateway_response(result)
        assert isinstance(result.data, dict)
        items = result.data.get("items", [])
        next_cursor = result.data.get("next_cursor")
        return web.json_response(
            {
                "locale": session.preferred_locale,
                "authorization": {"allowed": True},
                "resource": {
                    "kind": "tournaments",
                    "state": "ready" if items else "empty",
                    "role": operation.role,
                    "navigation_version": result.data.get("navigation_version", 0),
                    "total": result.data.get("total", len(items)),
                    "items": items,
                },
                "pagination": {"next": next_cursor} if next_cursor else {},
            }
        )

    async def _tournament_info(self, request: web.Request) -> web.Response:
        operation = TournamentInfoOperation(
            action=ActionCode.TOURNAMENT_INFO,
            tournament_id=self._tournament_id(request),
            role=request.query.get("role", "player"),  # type: ignore[arg-type]
        )
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _player_profile(self, request: web.Request) -> web.Response:
        operation = PlayerProfileOperation(
            action=ActionCode.PLAYER_PROFILE,
            player_id=self._path_uuid(request, "player_id"),
            ruleset_key=request.query.get("ruleset") or None,
        )
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _player_game(self, request: web.Request) -> web.Response:
        operation = PlayerGameResultsOperation(
            action=ActionCode.PLAYER_GAME_RESULTS,
            player_id=self._path_uuid(request, "player_id"),
            game_id=self._path_uuid(request, "game_id"),
        )
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _register(self, request: web.Request) -> web.Response:
        operation = TournamentRegisterOperation(
            action=ActionCode.TOURNAMENT_REGISTER,
            tournament_id=self._tournament_id(request),
        )
        _, result = await self._mutation(request, operation)
        return self._gateway_response(result)

    @staticmethod
    def _packet_page_options(request: web.Request) -> dict[str, object]:
        fields = {"name", "author", "year_from", "year_to", "publication_from",
                  "publication_to", "cursor", "packet_id"}
        return {"limit": request.query.get("limit", "25"),
                **{key: request.query[key] for key in fields if request.query.get(key)}}

    async def _tournament_packet_page(self, request: web.Request) -> web.Response:
        operation = TournamentPacketListOperation.model_validate({
            "action": ActionCode.TOURNAMENT_PACKET_LIST,
            "tournament_id": self._path_uuid(request, "tournament_id"),
            **self._packet_page_options(request),
        })
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _lobby_packet_page(self, request: web.Request) -> web.Response:
        session, lobby_id = await self._resolve_lobby_reference(
            request, request.match_info["launch_ref"], action=ActionCode.LOBBY_INFO,
        )
        operation = LobbyInfoOperation.model_validate({
            "action": ActionCode.LOBBY_INFO, "lobby_id": lobby_id,
            **self._packet_page_options(request),
        })
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request),
        )
        return self._gateway_response(result)

    async def _packet_block(self, request: web.Request) -> web.Response:
        command = request.match_info["command"]
        if command not in {"block", "unblock"}:
            raise web.HTTPNotFound()
        action = ActionCode.PACKET_BLOCK if command == "block" else ActionCode.PACKET_UNBLOCK
        operation = PacketBlockOperation(
            action=action,
            packet_id=self._path_uuid(request, "packet_id"),
        )
        _, result = await self._mutation(request, operation)
        return self._gateway_response(result)

    async def _set_chat_game_time(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        planned_at = body.get("planned_at")
        if planned_at is not None and not isinstance(planned_at, str):
            raise ValueError("planned_at must be an ISO 8601 string or null")
        operation = TournamentChatGameTimeOperation.model_validate(
            {
                "action": ActionCode.TOURNAMENT_CHAT_GAME_TIME,
                "chat_id": self._path_uuid(request, "chat_id"),
                "planned_at": planned_at,
            }
        )
        _, result = await self._mutation(request, operation)
        return self._gateway_response(result)

    async def _select(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        operation = NavigationTournamentSetOperation.model_validate(
            {
                "action": ActionCode.NAVIGATION_TOURNAMENT_SET,
                "mode": body.get("mode"),
                "tournament_id": self._tournament_id(request),
                "expected_version": body.get("expected_version"),
            }
        )
        session, result = await self._mutation(request, operation)
        if self.selection_notifier is not None and result.ok and result.data is not None:
            try:
                await self.selection_notifier.notify_selected(
                    session.principal.telegram_user_id,
                    result.data,
                )
            except Exception:
                LOGGER.exception(
                    "Failed to push selected tournament context player_id=%s",
                    session.principal.player_id,
                )
        return self._gateway_response(result)

    async def _mutate_lobby(self, request: web.Request) -> web.Response:
        commands = {
            "ready": ActionCode.LOBBY_READY_UPDATE,
            "role": ActionCode.LOBBY_ROLE_UPDATE,
            "kick": ActionCode.LOBBY_KICK,
            "settings": ActionCode.LOBBY_SETTINGS_UPDATE,
            "packet-select": ActionCode.LOBBY_PACKET_SELECT,
            "packet-remove": ActionCode.LOBBY_PACKET_REMOVE,
            "leave": ActionCode.LOBBY_LEAVE,
            "cancel": ActionCode.LOBBY_CANCEL,
            "start": ActionCode.LOBBY_START,
            "search-start": ActionCode.LOBBY_SEARCH_START,
            "search-cancel": ActionCode.LOBBY_SEARCH_CANCEL,
        }
        command = request.match_info["command"]
        action = commands.get(command)
        if action is None:
            raise web.HTTPNotFound()
        body = await self._json_body(request)
        session, lobby_id = await self._resolve_lobby_reference(
            request,
            request.match_info["launch_ref"],
            action=action,
            mutation=True,
        )
        common = {
            "action": action,
            "lobby_id": lobby_id,
            "expected_version": body.get("expected_version"),
        }
        if action == ActionCode.LOBBY_READY_UPDATE:
            operation: GatewayOperation = LobbyReadyUpdateOperation.model_validate(
                {**common, "ready": body.get("ready")}
            )
        elif action == ActionCode.LOBBY_KICK:
            operation = LobbyKickOperation.model_validate(
                {**common, "player_id": body.get("player_id")}
            )
        elif action == ActionCode.LOBBY_ROLE_UPDATE:
            operation = LobbyRoleUpdateOperation.model_validate(
                {
                    **common,
                    "role": body.get("role"),
                    "confirm_fresh": body.get("confirm_fresh", False),
                }
            )
        elif action == ActionCode.LOBBY_SETTINGS_UPDATE:
            operation = LobbySettingsUpdateOperation.model_validate(
                {**common, "changes": body.get("changes")}
            )
        elif action in {ActionCode.LOBBY_PACKET_SELECT, ActionCode.LOBBY_PACKET_REMOVE}:
            operation = LobbyPacketOperation.model_validate(
                {**common, "packet_id": body.get("packet_id"),
                 "include_snapshot": body.get("include_snapshot", True)}
            )
        else:
            operation = LobbySimpleMutationOperation.model_validate(common)
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _join_ongoing_lobby(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        operation = LobbyJoinOperation.model_validate(
            {
                "action": ActionCode.LOBBY_JOIN,
                "invitation_code": body.get("invitation_code"),
                "role": body.get("role", "player"),
                "confirm_fresh": body.get("confirm_fresh", False),
            }
        )
        _, result = await self._mutation(request, operation)
        return self._gateway_response(result)

    async def _observe_ongoing_game(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        operation = GameObserveOperation.model_validate(
            {
                "action": ActionCode.GAME_OBSERVE,
                "game_id": request.match_info["game_id"],
                "confirm_fresh": body.get("confirm_fresh", False),
            }
        )
        _, result = await self._mutation(request, operation)
        return self._gateway_response(result)

    async def _lobby_events(self, request: web.Request) -> web.Response:
        session, lobby_id = await self._resolve_lobby_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.LOBBY_EVENTS,
        )
        operation = LobbyEventsOperation.model_validate(
            {
                "action": ActionCode.LOBBY_EVENTS,
                "lobby_id": lobby_id,
                "after_sequence": request.query.get("after", "0"),
            }
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _update_manager_settings(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, tournament_id = await self._resolve_manager_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_MANAGER_SETTINGS_UPDATE,
            mutation=True,
        )
        operation = TournamentManagerSettingsUpdateOperation.model_validate(
            {
                "action": ActionCode.TOURNAMENT_MANAGER_SETTINGS_UPDATE,
                "tournament_id": tournament_id,
                **body,
            }
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _search_authors(self, request: web.Request) -> web.Response:
        raw_limit = request.query.get("limit", "20")
        operation = AuthorsSearchOperation.model_validate(
            {
                "action": ActionCode.AUTHORS_SEARCH,
                "query": request.query.get("query", ""),
                "cursor": request.query.get("cursor"),
                "limit": int(raw_limit),
            }
        )
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _create_author_link(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        operation = AuthorLinkCreateOperation.model_validate(
            {**body, "action": ActionCode.AUTHOR_LINK_CREATE}
        )
        _, result = await self._mutation(request, operation)
        return self._gateway_response(result)

    async def _search_manager_authors(self, request: web.Request) -> web.Response:
        session, _ = await self._resolve_manager_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.AUTHORS_SEARCH,
            expected_routes={"manager_settings", "manager_management"},
        )
        operation = AuthorsSearchOperation(
            action=ActionCode.AUTHORS_SEARCH,
            query=request.query.get("query", ""),
            limit=20,
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _create_manager_author(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, tournament_id = await self._resolve_manager_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_AUTHOR_CREATE,
            mutation=True,
            expected_routes={"manager_settings", "manager_management"},
        )
        operation = TournamentAuthorCreateOperation.model_validate(
            {
                "action": ActionCode.TOURNAMENT_AUTHOR_CREATE,
                "tournament_id": tournament_id,
                **body,
                "return_author": request.query.get("return_author") == "true",
            }
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _finalize_tournament(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, tournament_id = await self._resolve_manager_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_FINALIZE,
            mutation=True,
            expected_routes={"manager_settings", "manager_management"},
        )
        operation = TournamentFinalizeOperation.model_validate(
            {"action": ActionCode.TOURNAMENT_FINALIZE, "tournament_id": tournament_id, **body}
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _update_classic(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, tournament_id = await self._resolve_manager_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_CLASSIC_UPDATE,
            mutation=True,
        )
        operation = TournamentClassicUpdateOperation.model_validate(
            {
                **body,
                "action": ActionCode.TOURNAMENT_CLASSIC_UPDATE,
                "tournament_id": tournament_id,
            }
        )
        return self._gateway_response(
            await self.gateway.execute(
                session, operation, correlation_id=self._correlation_id(request)
            )
        )

    async def _set_registration_availability(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, tournament_id = await self._resolve_manager_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_REGISTRATION_OVERRIDE,
            mutation=True,
            expected_routes={"manager_management"},
        )
        operation = TournamentRegistrationOverrideOperation.model_validate(
            {
                "action": ActionCode.TOURNAMENT_REGISTRATION_OVERRIDE,
                "tournament_id": tournament_id,
                **body,
            }
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _decide_registration(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, tournament_id = await self._resolve_manager_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_REGISTRATION_DECIDE,
            mutation=True,
            expected_routes={"manager_management"},
        )
        operation = TournamentRegistrationDecideOperation.model_validate(
            {
                "action": ActionCode.TOURNAMENT_REGISTRATION_DECIDE,
                "tournament_id": tournament_id,
                "player_id": request.match_info["player_id"],
                "decision": body.get("decision"),
                "include_player_access": body.get("include_player_access", True),
            }
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _update_subscriptions(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, tournament_id = await self._resolve_manager_reference(
            request, request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_SUBSCRIPTIONS_UPDATE, mutation=True,
            expected_routes={"manager_management"},
        )
        operation = TournamentSubscriptionsUpdateOperation.model_validate({
            **body, "action": ActionCode.TOURNAMENT_SUBSCRIPTIONS_UPDATE,
            "tournament_id": tournament_id,
        })
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _admin_packet_page(self, request: web.Request) -> web.Response:
        _, result = await self._query(request, AdminPacketListOperation.model_validate({
            "action": ActionCode.ADMIN_PACKET_LIST, **request.query,
        }))
        return self._gateway_response(result)

    async def _get_packet_access(self, request: web.Request) -> web.Response:
        session, tournament_id = await self._resolve_manager_reference(
            request, request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_PACKET_ACCESS_GET,
            expected_routes={"manager_management"},
        )
        return self._gateway_response(await self.gateway.execute(
            session,
            TournamentPacketAccessGetOperation(
                action=ActionCode.TOURNAMENT_PACKET_ACCESS_GET,
                tournament_id=tournament_id,
                assignment_id=request.match_info["assignment_id"],
            ),
            correlation_id=self._correlation_id(request),
        ))

    async def _set_packet_access(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, tournament_id = await self._resolve_manager_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_PACKET_ACCESS_UPDATE,
            mutation=True,
            expected_routes={"manager_management"},
        )
        operation = TournamentPacketAccessUpdateOperation.model_validate(
            {
                "action": ActionCode.TOURNAMENT_PACKET_ACCESS_UPDATE,
                "tournament_id": tournament_id,
                **body,
            }
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _start_tournament(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, tournament_id = await self._resolve_manager_reference(
            request, request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_START, mutation=True,
            expected_routes={"manager_management"},
        )
        operation = TournamentStartOperation.model_validate({
            **body, "action": ActionCode.TOURNAMENT_START, "tournament_id": tournament_id,
        })
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _complete_tournament(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, tournament_id = await self._resolve_manager_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.TOURNAMENT_COMPLETE,
            mutation=True,
            expected_routes={"manager_management"},
        )
        operation = TournamentCompleteOperation.model_validate(
            {
                "action": ActionCode.TOURNAMENT_COMPLETE,
                "tournament_id": tournament_id,
                **body,
            }
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _existing_packet(self, request: web.Request) -> web.Response:
        command = request.match_info["command"]
        if command not in {"preview", "add"}:
            raise LookupError("Packet command not found")
        action = (ActionCode.PACKET_EXISTING_ADD if command == "add"
                  else ActionCode.PACKET_EXISTING_PREVIEW)
        session, tournament_id = await self._resolve_manager_reference(
            request, request.match_info["launch_ref"], action=action,
            mutation=True, expected_routes={"manager_management"},
        )
        model = PacketExistingAddOperation if command == "add" else PacketExistingPreviewOperation
        operation = model.model_validate({
            **await self._json_body(request), "action": action, "tournament_id": tournament_id,
        })
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _management_packet(self, request: web.Request) -> web.Response:
        command = request.match_info.get("command", "get")
        actions = {
            "get": ActionCode.PACKET_MANAGEMENT_GET,
            "save": ActionCode.PACKET_MANAGEMENT_UPDATE,
            "delete": ActionCode.PACKET_MANAGEMENT_DELETE,
            "release": ActionCode.PACKET_MANAGEMENT_RELEASE,
        }
        if command not in actions or (request.method == "POST" and command == "get"):
            raise LookupError("Packet command not found")
        mutation = request.method == "POST"
        body = await self._json_body(request) if mutation else {}
        session, tournament_id = await self._resolve_manager_reference(
            request, request.match_info["launch_ref"], action=actions[command],
            mutation=mutation, expected_routes={"manager_management"},
        )
        model = (
            PacketManagementGetOperation if not mutation
            else PacketManagementUpdateOperation if command == "save"
            else PacketManagementActionOperation
        )
        operation = model.model_validate({
            **body, "action": actions[command], "tournament_id": tournament_id,
            "assignment_id": request.match_info["assignment_id"],
        })
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _packet_draft(self, request: web.Request) -> web.Response:
        session, draft_id = await self._resolve_packet_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.PACKET_DRAFT_GET,
        )
        result = await self.gateway.execute(
            session,
            PacketDraftGetOperation(action=ActionCode.PACKET_DRAFT_GET, draft_id=draft_id),
            correlation_id=self._correlation_id(request),
        )
        return self._gateway_response(result)

    async def _update_packet_draft(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, draft_id = await self._resolve_packet_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.PACKET_DRAFT_UPDATE,
            mutation=True,
        )
        operation = PacketDraftUpdateOperation.model_validate(
            {
                **body,
                "action": ActionCode.PACKET_DRAFT_UPDATE,
                "draft_id": draft_id,
            }
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return self._gateway_response(result)

    async def _decide_packet_draft(self, request: web.Request) -> web.Response:
        decision = request.match_info["decision"]
        actions = {
            "publish": ActionCode.PACKET_DRAFT_PUBLISH,
            "reject": ActionCode.PACKET_DRAFT_REJECT,
        }
        action = actions.get(decision)
        if action is None:
            raise LookupError("Packet draft decision not found")
        session, draft_id = await self._resolve_packet_reference(
            request,
            request.match_info["launch_ref"],
            action=action,
            mutation=True,
        )
        result = await self.gateway.execute(
            session,
            PacketDraftDecisionOperation(action=action, draft_id=draft_id),
            correlation_id=self._correlation_id(request),
        )
        return self._gateway_response(result)

    async def _search_packet_authors(self, request: web.Request) -> web.Response:
        session, _ = await self._resolve_packet_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.AUTHORS_SEARCH,
        )
        result = await self.gateway.execute(
            session,
            AuthorsSearchOperation(
                action=ActionCode.AUTHORS_SEARCH,
                query=request.query.get("query", ""),
                limit=20,
            ),
            correlation_id=self._correlation_id(request),
        )
        return self._gateway_response(result)

    async def _create_packet_author(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        session, draft_id = await self._resolve_packet_reference(
            request,
            request.match_info["launch_ref"],
            action=ActionCode.PACKET_DRAFT_AUTHOR_CREATE,
            mutation=True,
        )
        result = await self.gateway.execute(
            session,
            PacketDraftAuthorCreateOperation.model_validate(
                {
                    **body,
                    "action": ActionCode.PACKET_DRAFT_AUTHOR_CREATE,
                    "draft_id": draft_id,
                }
            ),
            correlation_id=self._correlation_id(request),
        )
        return self._gateway_response(result)

    async def _resolve_manager_reference(
        self,
        request: web.Request,
        raw_reference: str,
        *,
        action: ActionCode,
        mutation: bool = False,
        expected_routes: set[str] | None = None,
    ) -> tuple[MiniAppSessionContext, UUID]:
        authorization = {
            "origin": self._origin(request),
            "method": request.method,
            "action": action,
        }
        if mutation:
            authorization.update(
                {
                    "csrf_token": request.headers.get("X-CSRF-Token"),
                    "idempotency_key": request.headers.get("X-Idempotency-Key"),
                    "content_type": request.content_type,
                }
            )
        session = await self.auth.authorize_request(self._session_token(request), **authorization)
        player_id = session.principal.player_id
        if player_id is None:
            raise MiniAppAuthenticationError("Player identity is missing")
        if re.fullmatch(r"[0-9a-fA-F-]{36}", raw_reference):
            # Direct website URLs still pass through the gateway and current manager checks.
            return session, UUID(raw_reference)
        if self.launch_references is None:
            raise LookupError("Launch-reference service is unavailable")
        resolved = await self.launch_references.resolve(raw_reference, player_id=player_id)
        routes = expected_routes or {"manager_settings"}
        # Both views manage the same tournament under the same current manager role.
        if routes & {"manager_settings", "manager_management"}:
            routes = routes | {"manager_settings", "manager_management"}
        if resolved.route not in routes:
            raise LookupError("Manager tournament launch reference not found")
        return session, resolved.target_id

    async def _resolve_packet_reference(
        self,
        request: web.Request,
        raw_reference: str,
        *,
        action: ActionCode,
        mutation: bool = False,
    ) -> tuple[MiniAppSessionContext, UUID]:
        if self.launch_references is None:
            raise LookupError("Launch-reference service is unavailable")
        authorization: dict[str, object] = {
            "origin": self._origin(request),
            "method": request.method,
            "action": action,
        }
        if mutation:
            authorization.update(
                {
                    "csrf_token": request.headers.get("X-CSRF-Token"),
                    "idempotency_key": request.headers.get("X-Idempotency-Key"),
                    "content_type": request.content_type,
                }
            )
        session = await self.auth.authorize_request(
            self._session_token(request),
            **authorization,  # type: ignore[arg-type]
        )
        player_id = session.principal.player_id
        if player_id is None:
            raise MiniAppAuthenticationError("Player identity is missing")
        resolved = await self.launch_references.resolve(raw_reference, player_id=player_id)
        if resolved.route != "packet_draft":
            raise LookupError("Packet draft launch reference not found")
        return session, resolved.target_id

    async def _resolve_lobby_reference(
        self,
        request: web.Request,
        raw_reference: str,
        *,
        action: ActionCode,
        mutation: bool = False,
    ) -> tuple[MiniAppSessionContext, UUID]:
        if self.launch_references is None:
            raise LookupError("Launch-reference service is unavailable")
        authorization = {
            "origin": self._origin(request),
            "method": request.method,
            "action": action,
        }
        if mutation:
            authorization.update(
                {
                    "csrf_token": request.headers.get("X-CSRF-Token"),
                    "idempotency_key": request.headers.get("X-Idempotency-Key"),
                    "content_type": request.content_type,
                }
            )
        session = await self.auth.authorize_request(self._session_token(request), **authorization)
        player_id = session.principal.player_id
        if player_id is None:
            raise MiniAppAuthenticationError("Player identity is missing")
        resolved = await self.launch_references.resolve(raw_reference, player_id=player_id)
        if resolved.route != "lobby":
            raise LookupError("Lobby launch reference not found")
        return session, resolved.target_id

    async def _library_access(self, request: web.Request) -> web.Response:
        actions = {"view": ActionCode.LIBRARY_VIEW, "download": ActionCode.LIBRARY_DOWNLOAD}
        command = request.match_info["command"]
        if command not in actions:
            raise web.HTTPNotFound()
        body = await self._json_body(request)
        operation = LibraryAccessOperation.model_validate({
            **body, "action": actions[command], "version_id": request.match_info["version_id"],
        })
        _, result = await self._mutation(request, operation)
        return self._gateway_response(result)

    async def _knowledge_facts(self, request: web.Request) -> web.Response:
        _, result = await self._query(
            request,
            KnowledgeFactsOperation.model_validate(
                {
                    **{key: value for key, value in request.query.items() if key != "tags"},
                    "tags": request.query.getall("tags", []),
                    "action": ActionCode.KNOWLEDGE_FACTS,
                }
            ),
        )
        return self._gateway_response(result)

    async def _knowledge_fact(self, request: web.Request) -> web.Response:
        _, result = await self._query(
            request,
            KnowledgeFactOperation(
                action=ActionCode.KNOWLEDGE_FACT, fact_id=UUID(request.match_info["fact_id"])
            ),
        )
        return self._gateway_response(result)

    async def _knowledge_image(self, request: web.Request) -> web.Response:
        _, result = await self._query(request, KnowledgeImageOperation(
            action=ActionCode.KNOWLEDGE_IMAGE, image_id=UUID(request.match_info["image_id"])
        ))
        if not result.ok:
            return self._gateway_response(result)
        return web.Response(
            body=base64.b64decode(result.data["source_base64"], validate=True),
            content_type=result.data["content_type"],
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def _knowledge_tags(self, request: web.Request) -> web.Response:
        _, result = await self._query(
            request, KnowledgeTagOperation(action=ActionCode.KNOWLEDGE_TAGS)
        )
        return self._gateway_response(result)

    async def _knowledge_link_urls(self, result: GatewayResponse) -> GatewayResponse:
        if not result.ok or not isinstance(result.data, dict):
            return result
        data = dict(result.data)
        links = data.get("links") if "links" in data else [data] if "token" in data else []
        if not links:
            return result
        username = None
        if self.selection_notifier is not None:
            try:
                username = await self.selection_notifier.bot_username()
                if re.fullmatch(r"[A-Za-z0-9_]+", username) is None:
                    username = None
            except Exception:
                # Never log bearer links or Telegram exceptions containing credentials.
                LOGGER.warning("Knowledge share launch bot identity is unavailable")
        decorated = [{
            **link, "app_url": link["url"], "launch_available": username is not None,
            "url": knowledge_import_bot_url(username, link["token"]) if username else None,
        } for link in links]
        if "links" in data:
            data["links"] = decorated
        else:
            data = decorated[0]
        return result.model_copy(update={"data": data})

    async def _knowledge_sharing(self, request: web.Request) -> web.Response:
        _, result = await self._query(
            request, KnowledgeSharingOperation(action=ActionCode.KNOWLEDGE_SHARING)
        )
        return self._gateway_response(await self._knowledge_link_urls(result))

    async def _knowledge_dissections(self, request: web.Request) -> web.Response:
        _, result = await self._query(
            request, KnowledgeDissectionsOperation(action=ActionCode.KNOWLEDGE_DISSECTIONS)
        )
        return self._gateway_response(result)

    async def _best_buzz_preview(self, request: web.Request) -> web.Response:
        _, result = await self._query(request, BestBuzzPreviewOperation.model_validate({
            **request.query, "action": ActionCode.BEST_BUZZ_PREVIEW,
        }))
        return self._gateway_response(result)

    async def _knowledge_themes(self, request: web.Request) -> web.Response:
        _, result = await self._query(request, KnowledgeThemesOperation.model_validate({
            **request.query, "action": ActionCode.KNOWLEDGE_THEMES,
        }))
        return self._gateway_response(result)

    async def _knowledge_anki_export(self, request: web.Request) -> web.Response:
        _, result = await self._query(
            request, KnowledgeAnkiExportOperation(action=ActionCode.KNOWLEDGE_ANKI_EXPORT)
        )
        if not result.ok:
            return self._gateway_response(result)
        return web.Response(
            body=base64.b64decode(result.data["source_base64"], validate=True),
            content_type=result.data["content_type"],
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": 'attachment; filename="' + result.data["filename"] + '"',
            },
        )

    async def _knowledge_imports(self, request: web.Request) -> web.Response:
        _, result = await self._query(request, KnowledgeImportsOperation.model_validate({
            **request.query, "action": ActionCode.KNOWLEDGE_IMPORTS,
        }))
        return self._gateway_response(result)

    async def _knowledge_import_detail(self, request: web.Request) -> web.Response:
        _, result = await self._query(request, KnowledgeImportDetailOperation(
            action=ActionCode.KNOWLEDGE_IMPORT_DETAIL,
            import_id=UUID(request.match_info["import_id"]),
        ))
        return self._gateway_response(result)

    async def _training_entitlements(self, request: web.Request) -> web.Response:
        _, result = await self._query(
            request, TrainingEntitlementsOperation(action=ActionCode.TRAINING_ENTITLEMENTS)
        )
        return self._gateway_response(result)

    async def _analysis_status(self, request: web.Request) -> web.Response:
        _, result = await self._query(
            request,
            AnalysisStatusOperation(
                action=ActionCode.ANALYSIS_STATUS, request_id=request.query.get("request_id", "")
            ),
        )
        return self._gateway_response(result)

    async def _knowledge_mutation(self, request: web.Request) -> web.Response:
        operations = {
            "create": (KnowledgeSaveOperation, ActionCode.KNOWLEDGE_CREATE),
            "update": (KnowledgeSaveOperation, ActionCode.KNOWLEDGE_UPDATE),
            "delete": (KnowledgeDeleteOperation, ActionCode.KNOWLEDGE_DELETE),
            "image_upload": (KnowledgeImageUploadOperation, ActionCode.KNOWLEDGE_IMAGE_UPLOAD),
            "tag_create": (KnowledgeTagOperation, ActionCode.KNOWLEDGE_TAG_CREATE),
            "tag_rename": (KnowledgeTagOperation, ActionCode.KNOWLEDGE_TAG_RENAME),
            "tag_delete": (KnowledgeTagOperation, ActionCode.KNOWLEDGE_TAG_DELETE),
            "link_create": (KnowledgeSharingOperation, ActionCode.KNOWLEDGE_LINK_CREATE),
            "link_deactivate": (KnowledgeSharingOperation, ActionCode.KNOWLEDGE_LINK_DEACTIVATE),
            "import": (KnowledgeSharingOperation, ActionCode.KNOWLEDGE_IMPORT),
            "grant": (KnowledgeSharingOperation, ActionCode.KNOWLEDGE_GRANT),
            "revoke": (KnowledgeSharingOperation, ActionCode.KNOWLEDGE_REVOKE),
            "dissect": (PacketAnalysisOperation, ActionCode.KNOWLEDGE_DISSECT),
            "theme_preview": (KnowledgeThemePreviewOperation, ActionCode.KNOWLEDGE_THEME_PREVIEW),
            "import_decide": (KnowledgeImportDecideOperation, ActionCode.KNOWLEDGE_IMPORT_DECIDE),
            "anki_import": (KnowledgeAnkiImportOperation, ActionCode.KNOWLEDGE_ANKI_IMPORT),
            "anki_classify": (KnowledgeAnkiClassifyOperation, ActionCode.KNOWLEDGE_ANKI_CLASSIFY),
            "best_buzz": (PacketAnalysisOperation, ActionCode.BEST_BUZZ_PREPARE),
            "cancel": (AnalysisStatusOperation, ActionCode.ANALYSIS_CANCEL),
        }
        choice = operations.get(request.match_info["command"])
        if choice is None:
            raise web.HTTPNotFound()
        contract, action = choice
        body = await self._json_body(request)
        _, result = await self._mutation(
            request, contract.model_validate({**body, "action": action})
        )
        if action in (ActionCode.KNOWLEDGE_LINK_CREATE, ActionCode.KNOWLEDGE_LINK_DEACTIVATE):
            result = await self._knowledge_link_urls(result)
        return self._gateway_response(result)

    async def _training_packets(self, request: web.Request) -> web.Response:
        operation = TrainingPacketListOperation.model_validate({
            **request.query, "action": ActionCode.TRAINING_PACKETS,
        })
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _training_history_list(self, request: web.Request) -> web.Response:
        operation = TrainingHistoryListOperation.model_validate({
            **request.query, "action": ActionCode.TRAINING_HISTORY,
        })
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _training_history_detail(self, request: web.Request) -> web.Response:
        operation = TrainingHistoryDetailOperation(
            action=ActionCode.TRAINING_HISTORY_DETAIL,
            session_id=self._path_uuid(request, "session_id"),
            cursor=request.query.get("cursor"),
            limit=int(request.query.get("limit", "25")),
        )
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _training_current(self, request: web.Request) -> web.Response:
        _, result = await self._query(
            request, TrainingCurrentOperation(action=ActionCode.TRAINING_CURRENT),
        )
        return self._gateway_response(result)

    async def _training_view(self, request: web.Request) -> web.Response:
        _, result = await self._query(request, TrainingViewOperation(
            action=ActionCode.TRAINING_VIEW, session_id=UUID(request.match_info["session_id"]),
        ))
        return self._gateway_response(result)

    async def _training_mutation(self, request: web.Request) -> web.Response:
        contracts = {
            "lobby": (TrainingLobbyOperation, ActionCode.TRAINING_LOBBY),
            "start": (TrainingStartOperation, ActionCode.TRAINING_START),
            "act": (TrainingActOperation, ActionCode.TRAINING_ACT),
            "upload": (TrainingUploadOperation, ActionCode.TRAINING_UPLOAD),
            "draft": (TrainingDraftDecideOperation, ActionCode.TRAINING_DRAFT_DECIDE),
            "retire": (TrainingRetireOperation, ActionCode.TRAINING_RETIRE),
            "access": (TrainingAccessOperation, ActionCode.TRAINING_ACCESS),
        }
        selected = contracts.get(request.match_info["command"])
        if selected is None:
            raise web.HTTPNotFound()
        contract, action = selected
        body = await self._json_body(request)
        _, result = await self._mutation(
            request, contract.model_validate({**body, "action": action}),
        )
        return self._gateway_response(result)

    async def _admin_ai_query(self, request: web.Request) -> web.Response:
        command = request.path.rsplit("/", 1)[-1]
        if command == "players":
            operation = AdminAIPlayersOperation.model_validate({
                **request.query, "action": ActionCode.ADMIN_AI_PLAYERS,
            })
        else:
            operation = AdminAIReadOperation(
                action=(ActionCode.ADMIN_AI_SETTINGS if command == "settings"
                        else ActionCode.ADMIN_AI_PROVIDER),
            )
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _admin_ai_mutation(self, request: web.Request) -> web.Response:
        contracts = {
            "settings": (AdminAIUpdateOperation, ActionCode.ADMIN_AI_UPDATE),
            "tier": (AdminAITierOperation, ActionCode.ADMIN_AI_TIER),
            "reset": (AdminAIResetOperation, ActionCode.ADMIN_AI_RESET),
        }
        contract, action = contracts[request.path.rsplit("/", 1)[-1]]
        body = await self._json_body(request)
        _, result = await self._mutation(request, contract.model_validate({
            **body, "action": action,
        }))
        return self._gateway_response(result)

    async def _admin_management_action(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        section = request.match_info["section"]
        command = request.match_info["command"]
        resource_id = request.match_info["resource_id"]
        if section == "tournaments" and command == "rating_weight":
            operation = AdminTournamentRatingWeightOperation.model_validate({
                **body, "action": ActionCode.ADMIN_TOURNAMENT_RATING_WEIGHT,
                "tournament_id": resource_id,
            })
        elif section == "tournaments":
            operation = AdminTournamentModerateOperation.model_validate({
                **body, "action": ActionCode.ADMIN_TOURNAMENT_MODERATE,
                "tournament_id": resource_id, "command": command,
            })
        elif section == "authors" and command == "link":
            operation = AdminAuthorLinkOperation.model_validate({
                **body, "action": ActionCode.ADMIN_AUTHOR_LINK, "author_id": resource_id,
            })
        elif section == "authors" and command == "merge":
            operation = AdminAuthorMergeOperation.model_validate({
                **body, "action": ActionCode.ADMIN_AUTHOR_MERGE, "author_id": resource_id,
            })
        elif section == "authors" and command in {"update", "split"}:
            contract, action = (
                (AdminAuthorUpdateOperation, ActionCode.ADMIN_AUTHOR_UPDATE)
                if command == "update"
                else (AdminAuthorSplitOperation, ActionCode.ADMIN_AUTHOR_SPLIT)
            )
            operation = contract.model_validate({
                **body, "action": action, "author_id": resource_id,
            })
        elif section == "link_requests" and command in {"approve", "reject"}:
            operation = AuthorLinkAdminDecideOperation.model_validate({
                **body,
                "action": ActionCode.AUTHOR_LINK_ADMIN_DECIDE,
                "request_id": resource_id,
                "approve": command == "approve",
            })
        elif section == "packets":
            operation = AdminPacketAccessOperation.model_validate({
                **body, "action": ActionCode.ADMIN_PACKET_ACCESS,
                "version_id": resource_id, "command": command,
            })
        elif section == "players" and command in {"ban", "unban"}:
            contract, action = ((PlayerBanOperation, ActionCode.PLAYER_BAN) if command == "ban"
                               else (PlayerUnbanOperation, ActionCode.PLAYER_UNBAN))
            operation = contract.model_validate({**body, "action": action, "target": resource_id})
        else:
            raise web.HTTPNotFound()
        _, result = await self._mutation(request, operation)
        return self._gateway_response(result)

    async def _admin_suspicion_ledger(self, request: web.Request) -> web.Response:
        raw_limit = request.query.get("limit", "50")
        operation = AdminSuspicionLedgerOperation.model_validate(
            {
                "action": ActionCode.ADMIN_SUSPICION_LEDGER,
                "limit": int(raw_limit),
            }
        )
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _admin_suspicion_events(self, request: web.Request) -> web.Response:
        operation = AdminSuspicionInspectOperation.model_validate(
            {
                "action": ActionCode.ADMIN_SUSPICION_INSPECT,
                "player_id": request.match_info["player_id"],
            }
        )
        _, result = await self._query(request, operation)
        return self._gateway_response(result)

    async def _admin_suspicion_clear(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        operation = AdminSuspicionClearOperation.model_validate(
            {
                "action": ActionCode.ADMIN_SUSPICION_CLEAR,
                "player_id": request.match_info["player_id"],
                "note": body.get("note"),
            }
        )
        _, result = await self._mutation(request, operation)
        return self._gateway_response(result)

    async def _query(
        self, request: web.Request, operation: GatewayOperation
    ) -> tuple[MiniAppSessionContext | PublicBrowserContext, GatewayResponse]:
        public_actions = {
            ActionCode.PLAYER_LIST, ActionCode.PLAYER_PROFILE, ActionCode.PLAYER_GAME_RESULTS,
            ActionCode.TOURNAMENT_LIST, ActionCode.TOURNAMENT_INFO,
            ActionCode.TOURNAMENT_PROFILE,
        }
        if SESSION_COOKIE not in request.cookies and operation.action in public_actions:
            self.auth.security_policy.response_headers(self._origin(request))
            session = PublicBrowserContext(action=ActionCode(operation.action))
        else:
            session = await self.auth.authorize_request(
                self._session_token(request),
                origin=self._origin(request),
                method=request.method,
                action=ActionCode(operation.action),
            )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return session, result

    async def _mutation(
        self, request: web.Request, operation: GatewayOperation
    ) -> tuple[MiniAppSessionContext, GatewayResponse]:
        session = await self.auth.authorize_request(
            self._session_token(request),
            origin=self._origin(request),
            method=request.method,
            action=ActionCode(operation.action),
            csrf_token=request.headers.get("X-CSRF-Token"),
            idempotency_key=request.headers.get("X-Idempotency-Key"),
            content_type=request.content_type,
        )
        result = await self.gateway.execute(
            session, operation, correlation_id=self._correlation_id(request)
        )
        return session, result

    async def _static(self, request: web.Request) -> web.StreamResponse:
        if any(urlsplit(origin).netloc.casefold() == request.host.casefold()
               for origin in self.website_origins):
            raise web.HTTPNotFound()
        assert self.web_dist is not None
        relative = request.match_info.get("path", "")
        candidate = (self.web_dist / relative).resolve()
        if relative and candidate.is_relative_to(self.web_dist) and candidate.is_file():
            cache_control = "no-cache"
            if (
                relative.startswith("assets/")
                and candidate.suffix != ".html"
                and re.search(r"-[A-Za-z0-9_-]{8,}\.[^.]+$", candidate.name)
            ):
                cache_control = "public, max-age=31536000, immutable"
            headers = {"Cache-Control": cache_control}
            return web.FileResponse(candidate, headers=headers)
        if relative.startswith("assets/"):
            raise web.HTTPNotFound()
        index = self.web_dist / "index.html"
        if not index.is_file():
            raise web.HTTPNotFound()
        # Each route must load the current build's hashed JavaScript and CSS assets.
        return web.FileResponse(index, headers={"Cache-Control": "no-cache"})

    @staticmethod
    async def _json_body(request: web.Request) -> dict[str, object]:
        try:
            value = await request.json()
        except Exception as error:
            raise ValueError("Request body must be JSON") from error
        if not isinstance(value, dict):
            raise ValueError("Request body must be an object")
        return value

    def _origin(self, request: web.Request) -> str:
        origin = request.headers.get("Origin")
        if origin:
            return origin
        referer = request.headers.get("Referer")
        if referer:
            parsed = urlsplit(referer)
            if parsed.scheme and parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}"
        for allowed in self.auth.security_policy.allowed_origins:
            if urlsplit(allowed).netloc.casefold() == request.host.casefold():
                return allowed
        raise MiniAppOriginError("Request origin is missing")

    @staticmethod
    def _session_token(request: web.Request) -> str:
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            raise MiniAppAuthenticationError("Authentication token is missing")
        return token

    @staticmethod
    def _tournament_id(request: web.Request) -> UUID:
        try:
            return UUID(request.match_info["tournament_id"])
        except (KeyError, ValueError) as error:
            raise ValueError("Tournament ID is invalid") from error

    @staticmethod
    def _path_uuid(request: web.Request, name: str) -> UUID:
        try:
            return UUID(request.match_info[name])
        except (KeyError, ValueError) as error:
            raise ValueError(f"Path identifier {name} is invalid") from error

    @staticmethod
    def _correlation_id(request: web.Request) -> UUID:
        raw = request.headers.get("X-Correlation-ID")
        if raw is None:
            return uuid4()
        try:
            return UUID(raw)
        except ValueError as error:
            raise ValueError("Correlation ID is invalid") from error

    @staticmethod
    def _session_payload(credentials: MiniAppSessionCredentials) -> dict[str, str]:
        return {
            "csrf_token": credentials.csrf_token,
            "expires_at": credentials.expires_at.isoformat(),
            "locale": credentials.locale,
        }

    def _set_session_cookie(
        self, response: web.Response, credentials: MiniAppSessionCredentials, *, origin: str
    ) -> None:
        # Telegram's Linux shell embeds Mini Apps in a cross-site iframe.
        same_site = (
            credentials.cookie_same_site
            if MiniAppAuthService.normalize_origin(origin) in self.website_origins
            else "None"
        )
        response.set_cookie(
            credentials.cookie_name,
            credentials.session_token,
            path=credentials.cookie_path,
            secure=credentials.cookie_secure,
            httponly=credentials.cookie_http_only,
            samesite=same_site,
            max_age=max(
                1,
                int((credentials.expires_at - datetime.now(UTC)).total_seconds()),
            ),
        )

    @classmethod
    def _gateway_response(cls, response: GatewayResponse) -> web.Response:
        if response.ok:
            return web.json_response(response.data)
        assert response.error is not None
        statuses = {
            "authentication_required": 401,
            "forbidden": 403,
            "not_found": 404,
            "stale_write": 409,
            "idempotency_conflict": 409,
            "request_in_progress": 409,
            "feature_disabled": 403,
            "quota_exceeded": 429,
            "queued_cap_exceeded": 429,
        }
        return web.json_response(
            {
                "error": {
                    "code": response.error.code.value,
                    "message_key": response.error.message_key,
                    "details": response.error.details,
                    "retryable": response.error.retryable,
                    "correlation_id": str(response.correlation_id),
                }
            },
            status=statuses.get(response.error.code.value, 400),
        )

    @staticmethod
    def _error_response(code: str, status: int) -> web.Response:
        return web.json_response({"error": {"code": code, "retryable": False}}, status=status)

    @staticmethod
    def _route_not_found() -> web.Response:
        return web.json_response(
            {
                "locale": "ru",
                "authorization": {"allowed": False, "reason_code": "not_found"},
                "resource": {"state": "empty"},
            }
        )
