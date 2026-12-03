from nest_mcp.tools import jellyfin, jellyseerr
from helpers import load_tools, patch_http


async def test_jellyfin_sessions_only_active(monkeypatch):
    patch_http(monkeypatch, jellyfin, {
        "/Sessions": [
            {"UserName": "alice", "Client": "web", "DeviceName": "pc",
             "NowPlayingItem": {"Name": "Dune", "Type": "Movie", "RunTimeTicks": 1000},
             "PlayState": {"PositionTicks": 500, "IsPaused": False}, "TranscodingInfo": {"x": 1}},
            {"UserName": "bob"},  # idle, no NowPlayingItem -> filtered out
        ],
    })
    out = await load_tools(jellyfin)["jellyfin_sessions"]()
    assert len(out) == 1
    assert out[0]["user"] == "alice"
    assert out[0]["playing"] == "Dune"
    assert out[0]["position_pct"] == 50.0
    assert out[0]["transcoding"] is True


async def test_jellyfin_library_stats_merges_counts(monkeypatch):
    patch_http(monkeypatch, jellyfin, {
        "/Library/VirtualFolders": [{"Name": "Movies", "CollectionType": "movies",
                                     "ItemId": "1", "Locations": ["/m"]}],
        "/Items": {"TotalRecordCount": 42},
    })
    out = await load_tools(jellyfin)["jellyfin_library_stats"]()
    assert out[0]["name"] == "Movies"
    assert out[0]["movie_count"] == 42 and out[0]["episode_count"] == 42


async def test_seerr_requests_maps_filter(monkeypatch):
    patch_http(monkeypatch, jellyseerr, {
        "/api/v1/request": {"results": [
            {"id": 7, "status": 1, "type": "movie",
             "media": {"tmdbId": 603, "status": 3},
             "requestedBy": {"displayName": "alice"}, "createdAt": "t"},
        ]},
    })
    out = await load_tools(jellyseerr)["seerr_requests"](status="pending")
    assert out[0]["id"] == 7 and out[0]["requested_by"] == "alice"


async def test_seerr_stats_passthrough(monkeypatch):
    patch_http(monkeypatch, jellyseerr, {"/api/v1/request/count": {"pending": 2, "available": 5}})
    out = await load_tools(jellyseerr)["seerr_stats"]()
    assert out == {"pending": 2, "available": 5}


async def test_seerr_requests_resolves_titles_and_profile(monkeypatch):
    patch_http(monkeypatch, jellyseerr, {
        "/api/v1/request": {"results": [
            {"id": 1, "status": 1, "type": "movie", "media": {"tmdbId": 603, "status": 1}, "serverId": 0, "profileId": 8},
            {"id": 2, "status": 1, "type": "tv", "media": {"tmdbId": 9, "status": 1}},
            {"id": 3, "status": 1, "type": "movie", "media": {}},
        ]},
        "/api/v1/movie/603": {"title": "The Matrix", "releaseDate": "1999-03-31"},
        "/api/v1/tv/9": (500, {}),
    })
    out = await load_tools(jellyseerr)["seerr_requests"](limit=99)
    assert (out[0]["title"], out[0]["year"], out[0]["profile_id"], out[0]["server_id"]) == ("The Matrix", "1999", 8, 0)
    assert out[1]["title"] == "" and out[2]["tmdb_id"] == ""


SRV = {"id": 0, "name": "Radarr", "isDefault": True, "is4k": False, "apiKey": "SECRET", "hostname": "radarr",
       "activeProfileId": 8, "activeProfileName": "Max Quality", "activeDirectory": "/data/media/movies"}


async def test_seerr_arr_servers_hides_api_key(monkeypatch):
    patch_http(monkeypatch, jellyseerr, {"/api/v1/settings/radarr": [SRV], "/api/v1/settings/sonarr": []})
    out = await load_tools(jellyseerr)["seerr_arr_servers"]()
    assert out[0]["profile_name"] == "Max Quality" and "SECRET" not in str(out)


async def test_seerr_set_arr_profile_preview_apply_and_guards(monkeypatch):
    import json
    sent = {}

    def put(request):
        sent["body"] = json.loads(request.content)
        return {}

    patch_http(monkeypatch, jellyseerr, {
        "/api/v1/settings/radarr": [SRV],
        "/api/v1/settings/radarr/0/profiles": [{"id": 8, "name": "Max Quality"}, {"id": 9, "name": "No Remux"}],
        "/api/v1/settings/radarr/0": put,
    })
    t = load_tools(jellyseerr)["seerr_set_arr_profile"]
    prev = await t(service="radarr", server_id=0, profile_id=9)
    assert prev["to"]["profile_name"] == "No Remux" and not prev["applied"] and not sent
    done = await t(service="radarr", server_id=0, profile_id=9, apply=True)
    assert done["applied"] and sent["body"]["activeProfileId"] == 9 and sent["body"]["activeProfileName"] == "No Remux"
    assert sent["body"]["apiKey"] == "SECRET" and sent["body"]["hostname"] == "radarr"
    import pytest
    with pytest.raises(ValueError):
        await t(service="radarr", server_id=0, profile_id=99)
    with pytest.raises(ValueError):
        await t(service="radarr", server_id=5, profile_id=9)


async def test_seerr_request_action_and_update(monkeypatch):
    import json
    import pytest
    calls = []

    def approve(request):
        calls.append(("approve", request.method))
        return {}

    def put(request):
        calls.append(("put", json.loads(request.content)))
        return {}

    req = {"id": 4, "status": 1, "type": "movie", "media": {"tmdbId": 5}, "serverId": 0, "profileId": 8, "rootFolder": "/m",
           "requestedBy": {"displayName": "a"}}
    patch_http(monkeypatch, jellyseerr, {"/api/v1/request/4": lambda r: (200, req) if r.method == "GET" else put(r),
                                         "/api/v1/request/4/approve": approve,
                                         "/api/v1/request/9": {**req, "id": 9, "status": 2}})
    act = load_tools(jellyseerr)["seerr_request_action"]
    assert not (await act(request_id=4, action="approve"))["applied"] and not calls
    assert (await act(request_id=4, action="approve", apply=True))["applied"] and calls == [("approve", "POST")]
    upd = load_tools(jellyseerr)["seerr_update_request"]
    assert (await upd(request_id=4, profile_id=9))["to"] == {"server_id": 0, "profile_id": 9}
    assert (await upd(request_id=4, profile_id=9, apply=True))["applied"]
    assert calls[-1][1] == {"mediaType": "movie", "serverId": 0, "profileId": 9, "rootFolder": "/m", "tags": []}
    with pytest.raises(ValueError):
        await upd(request_id=9, profile_id=9)
