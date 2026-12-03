import asyncio
from typing import Literal

from mcp.server.mcpserver import MCPServer
from nest_mcp import config
from nest_mcp.http_client import make_client


def _headers() -> dict:
    return {"X-Api-Key": config.jellyseerr.key}


def register(mcp: MCPServer) -> None:

    @mcp.tool()
    async def seerr_requests(status: str = "pending", limit: int = 25) -> list[dict]:
        """List Seerr media requests, newest first (max `limit`, up to 50). Status: 'pending', 'approved', 'declined', 'available', or '' for all. Each row has the resolved `title` and `year` (one lookup per request, blank if it fails), the `tmdb_id`, and where it will go: `server_id` and `profile_id` (the quality profile the request carries; names via seerr_arr_servers / arr_config). Use `id` with seerr_request_action and seerr_update_request."""
        limit = max(1, min(limit, 50))
        params: dict = {"take": limit, "sort": "added"}
        if status:
            # 1=pending, 2=approved, 3=declined, 4=available, 5=processing
            status_map = {"pending": 1, "approved": 2, "declined": 3, "available": 4, "processing": 5}
            if status in status_map:
                params["filter"] = status
        async with make_client(config.jellyseerr.url, headers=_headers()) as client:
            resp = await client.get("/api/v1/request", params=params)
            resp.raise_for_status()
            results = resp.json().get("results", [])

            async def name(r: dict) -> tuple[str, str]:
                tmdb = (r.get("media") or {}).get("tmdbId")
                if not tmdb:
                    return "", ""
                try:
                    d = await client.get(f"/api/v1/{'tv' if r.get('type') == 'tv' else 'movie'}/{tmdb}")
                    d.raise_for_status()
                    body = d.json()
                    return body.get("title") or body.get("name") or "", (body.get("releaseDate") or body.get("firstAirDate") or "")[:4]
                except Exception:
                    return "", ""

            names = await asyncio.gather(*(name(r) for r in results))
            return [
                {
                    "id": r.get("id"),
                    "status": r.get("status"),
                    "type": r.get("type", ""),
                    "title": n[0], "year": n[1],
                    "tmdb_id": (r.get("media") or {}).get("tmdbId", ""),
                    "requested_by": (r.get("requestedBy") or {}).get("displayName", ""),
                    "created_at": r.get("createdAt", ""),
                    "media_status": (r.get("media") or {}).get("status", 0),
                    "server_id": r.get("serverId"), "profile_id": r.get("profileId"), "is4k": r.get("is4k", False),
                }
                for r, n in zip(results, names)
            ]

    @mcp.tool()
    async def seerr_stats() -> dict:
        """Get Seerr request counts by status and total media in library."""
        async with make_client(config.jellyseerr.url, headers=_headers()) as client:
            resp = await client.get("/api/v1/request/count")
            resp.raise_for_status()
            return resp.json()

    @mcp.tool()
    async def seerr_arr_servers() -> list[dict]:
        """The Radarr and Sonarr servers Seerr sends requests to, with the DEFAULT quality profile each new request gets (`profile_id` + `profile_name`), root folder, default flag, 4K flag and minimum availability. This is the setting that decides whether new requests arrive as remuxes. API keys are never returned. Read-only; change a profile with seerr_set_arr_profile."""
        out = []
        async with make_client(config.jellyseerr.url, headers=_headers()) as client:
            for service in ("radarr", "sonarr"):
                resp = await client.get(f"/api/v1/settings/{service}")
                resp.raise_for_status()
                for srv in resp.json():
                    out.append({
                        "service": service, "server_id": srv.get("id"), "name": srv.get("name", ""),
                        "default": srv.get("isDefault", False), "is4k": srv.get("is4k", False),
                        "profile_id": srv.get("activeProfileId"), "profile_name": srv.get("activeProfileName", ""),
                        "root_folder": srv.get("activeDirectory", ""),
                        "minimum_availability": srv.get("minimumAvailability", ""),
                    })
        return out

    @mcp.tool()
    async def seerr_set_arr_profile(service: Literal["radarr", "sonarr"], server_id: int, profile_id: int, apply: bool = False) -> dict:
        """[DESTRUCTIVE when apply=True] Preview (default) or change the default quality profile Seerr gives NEW requests on one Radarr/Sonarr server (server ids: seerr_arr_servers; profile ids as Radarr/Sonarr list them, see arr_config). Existing requests keep their profile (seerr_update_request changes pending ones). Seerr stores the profile id and its name together, so the name is looked up from the server and both are written; every other server setting is sent back unchanged. Confirm with the user before apply=True."""
        async with make_client(config.jellyseerr.url, headers=_headers(), timeout=30.0) as client:
            resp = await client.get(f"/api/v1/settings/{service}")
            resp.raise_for_status()
            srv = next((x for x in resp.json() if x.get("id") == server_id), None)
            if not srv:
                raise ValueError(f"Seerr has no {service} server {server_id}; see seerr_arr_servers")
            prof = await client.get(f"/api/v1/settings/{service}/{server_id}/profiles")
            prof.raise_for_status()
            profiles = {p["id"]: p.get("name", "") for p in prof.json()}
            if profile_id not in profiles:
                raise ValueError(f"{service} server {server_id} has no profile {profile_id}; known: {profiles}")
            out = {"server": srv.get("name", ""), "from": {"profile_id": srv.get("activeProfileId"), "profile_name": srv.get("activeProfileName", "")},
                   "to": {"profile_id": profile_id, "profile_name": profiles[profile_id]}, "applied": False}
            if not apply:
                return out
            put = await client.put(f"/api/v1/settings/{service}/{server_id}",
                                   json={**srv, "activeProfileId": profile_id, "activeProfileName": profiles[profile_id]})
            put.raise_for_status()
            return {**out, "applied": True, "note": "Seerr defaults only apply to new requests; check with seerr_arr_servers"}

    @mcp.tool()
    async def seerr_request_action(request_id: int, action: Literal["approve", "decline"], apply: bool = False) -> dict:
        """[DESTRUCTIVE when apply=True] Preview (default) or approve/decline one Seerr request. Approving sends it to Radarr/Sonarr and starts a download, with the quality profile the request carries (check it first in seerr_requests; seerr_update_request changes a pending one). Declining turns the request down. Confirm with the user before apply=True."""
        async with make_client(config.jellyseerr.url, headers=_headers()) as client:
            resp = await client.get(f"/api/v1/request/{request_id}")
            resp.raise_for_status()
            r = resp.json()
            out = {"request_id": request_id, "type": r.get("type", ""), "tmdb_id": (r.get("media") or {}).get("tmdbId"),
                   "status": r.get("status"), "requested_by": (r.get("requestedBy") or {}).get("displayName", ""),
                   "server_id": r.get("serverId"), "profile_id": r.get("profileId"), "action": action, "applied": False}
            if not apply:
                return out
            post = await client.post(f"/api/v1/request/{request_id}/{action}")
            post.raise_for_status()
            return {**out, "applied": True}

    @mcp.tool()
    async def seerr_update_request(request_id: int, profile_id: int, server_id: int = -1, apply: bool = False) -> dict:
        """[DESTRUCTIVE when apply=True] Preview (default) or change the quality profile (and optionally the Radarr/Sonarr server) of one PENDING Seerr request, before it is approved. Anything but pending is refused: an approved request is already in Radarr/Sonarr, so change it there (radarr_set_quality_profile). Confirm with the user before apply=True."""
        async with make_client(config.jellyseerr.url, headers=_headers()) as client:
            resp = await client.get(f"/api/v1/request/{request_id}")
            resp.raise_for_status()
            r = resp.json()
            if r.get("status") != 1:
                raise ValueError(f"request {request_id} is not pending (status {r.get('status')}); it is already with Radarr/Sonarr")
            new_server = r.get("serverId") if server_id < 0 else server_id
            out = {"request_id": request_id, "type": r.get("type", ""), "tmdb_id": (r.get("media") or {}).get("tmdbId"),
                   "from": {"server_id": r.get("serverId"), "profile_id": r.get("profileId")},
                   "to": {"server_id": new_server, "profile_id": profile_id}, "applied": False}
            if not apply:
                return out
            body = {"mediaType": r.get("type"), "serverId": new_server, "profileId": profile_id,
                    "rootFolder": r.get("rootFolder"), "languageProfileId": r.get("languageProfileId"), "tags": r.get("tags") or []}
            if r.get("type") == "tv":
                body["seasons"] = [s.get("seasonNumber") for s in (r.get("seasons") or [])]
            put = await client.put(f"/api/v1/request/{request_id}", json={k: v for k, v in body.items() if v is not None})
            put.raise_for_status()
            return {**out, "applied": True}
